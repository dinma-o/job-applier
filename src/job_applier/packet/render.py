"""Render a Packet to files: packet.md, resume.html, resume.md and packet.json.

Safety notes:
* Directory names come from ``slugify`` and are verified to stay inside the
  configured packets dir (no path traversal through company or job titles).
* Every dynamic value in HTML goes through ``html.escape``.
* The resume uses a model rewrite ONLY when it passed the faithfulness check;
  otherwise the original profile bullet text is used.
"""

from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path

from ..config import Settings
from ..models import Bullet, Company, Experience, Job, Profile, ScoreResult
from ..textutil import slugify
from ..validation import to_jsonable
from .models import BulletRewrite, FaithfulnessResult, Packet

FAKE_PREFIX = "fake:"


# --------------------------------------------------------------------------- paths


def packet_dir(settings: Settings, company_name: str, job: Job) -> Path:
    """{packets_dir}/{company}/{title[:50]}-{sha1(job_id)[:8]}, guaranteed inside packets_dir."""
    base = settings.path(settings.paths.packets_dir).resolve()
    digest = hashlib.sha1(job.job_id.encode()).hexdigest()[:8]
    target = base / slugify(company_name) / f"{slugify(job.title)[:50].strip('-')}-{digest}"
    resolved = target.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"packet path escapes packets dir: {resolved}")
    return resolved


# ------------------------------------------------------------------------ helpers


def _cell(text: str) -> str:
    """Make text safe for one markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def _usable_rewrites(
    rewrites: list[BulletRewrite], faithfulness: dict[str, FaithfulnessResult]
) -> dict[str, str]:
    out: dict[str, str] = {}
    for rw in rewrites:
        res = faithfulness.get(rw.source_bullet_id)
        if res is not None and res.ok and rw.source_bullet_id not in out:
            out[rw.source_bullet_id] = rw.suggested.strip()
    return out


def _ordered_experiences(profile: Profile) -> list[Experience]:
    # Stable sort keeps the profile order, pushing education to the end.
    return sorted(profile.experiences, key=lambda e: e.kind == "education")


def _span(e: Experience) -> str:
    return f"{e.start} - {e.end}" if e.start and e.end else (e.start or e.end)


def _bullet_text(b: Bullet, used: dict[str, str]) -> str:
    return used.get(b.id, b.text)


# ------------------------------------------------------------------ packet.md


def render_packet_markdown(
    packet: Packet, job: Job, company: Company | None, score: ScoreResult, profile: Profile,
    *, latex_resume: bool = False,
) -> str:
    """packet.md. ``latex_resume`` only changes which resume files the checklist points to."""
    name = company.name if company else job.company_id
    index = profile.bullet_index()
    out: list[str] = []
    add = out.append

    add(f"# {job.title} at {name}")
    add("")
    if packet.model.startswith(FAKE_PREFIX):
        add("> **PLACEHOLDER OUTPUT.** This packet came from the fake test provider. "
            "Nothing below is a real analysis. Do not use it.")
        add("")
    if packet.truncated:
        add("> **Note:** the job description was too long and was cut before scoring and "
            "generation. Read the full posting yourself.")
        add("")
    add(f"- Link: {job.url or job.apply_url or '(none)'}")
    add(f"- Location: {job.location or 'not stated'} ({job.remote.value})")
    add(f"- Tier: **{score.tier.value}**, match {score.match_pct:.0%} "
        f"({score.required_met} met, {score.required_partial} partial, {score.required_gap} gap)")
    add(f"- Generated: {packet.generated_at} by {packet.model}")
    if packet.notes:
        add("- Notes: " + "; ".join(packet.notes))
    add("")
    if score.assessment.summary:
        add(score.assessment.summary)
        add("")

    add("## Fit at a glance")
    add("")
    add("| Requirement | Required? | Status | Evidence bullets |")
    add("|---|---|---|---|")
    for r in score.assessment.requirements:
        add(f"| {_cell(r.requirement)} | {'yes' if r.required else 'nice-to-have'} "
            f"| {r.status.value} | {_cell(', '.join(r.evidence_bullet_ids) or '-')} |")
    if score.assessment.red_flags:
        add("")
        add("Red flags: " + "; ".join(score.assessment.red_flags))
    add("")

    add("## Suggested resume edits")
    add("")
    used_in = "resume.tex and resume.html" if latex_resume else "resume.html"
    add(f"Only edits marked passes are used in {used_in}. Review every one before applying.")
    add("")
    for rw in packet.bullets.rewrites:
        res = packet.faithfulness.get(rw.source_bullet_id)
        entry = index.get(rw.source_bullet_id)
        before = entry[1].text if entry else "(unknown bullet id)"
        if res is not None and res.ok:
            mark = "✅ passes faithfulness"
        else:
            reasons = "; ".join(res.unsupported) if res else "not checked"
            mark = f"⚠️ needs review: {reasons}"
        add(f"### [{rw.source_bullet_id}] {mark}")
        add(f"- Before: {before}")
        add(f"- After: {rw.suggested}")
        add(f"- Why: {rw.rationale}")
        add("")

    add("## Cover note")
    add("")
    add(packet.cover.cover_note.strip())
    add("")

    add("## Talking points")
    add("")
    for tp in packet.cover.talking_points:
        refs = f" (from: {', '.join(tp.bullet_ids)})" if tp.bullet_ids else ""
        add(f"- {tp.point}{refs}")
    add("")

    add("## Interview prep")
    add("")
    for q in packet.prep.questions:
        add(f"### {q.question}")
        add(f"- Why likely: {q.why_likely}")
        add(f"- Outline: {q.answer_outline}")
        if q.story_bullet_ids:
            add(f"- Stories: {', '.join(q.story_bullet_ids)}")
        add("")

    add("## Gaps and how to address them")
    add("")
    if packet.prep.gaps:
        for g in packet.prep.gaps:
            add(f"- **{g.requirement}**: {g.approach}")
    else:
        add("None identified.")
    add("")

    add("## Questions to ask them")
    add("")
    for q in packet.prep.questions_to_ask:
        add(f"- {q}")
    add("")

    add("## Your checklist")
    add("")
    add("- [ ] Review each suggested resume edit (especially any marked needs review)")
    if latex_resume:
        add("- [ ] Check resume.pdf (built from resume.tex). To tweak it, edit resume.tex and run "
            f"`./run resume {job.job_id}`; upload resume.pdf")
    else:
        add("- [ ] Finish your resume: open resume.html in Chrome, Print, Save as PDF")
    add("- [ ] Apply on the company site")
    add(f"- [ ] Record it: `./run applied {job.job_id}`")
    add("")
    return "\n".join(out)


# ----------------------------------------------------------------------- resume


def render_resume_markdown(
    profile: Profile,
    rewrites: list[BulletRewrite],
    faithfulness: dict[str, FaithfulnessResult],
    *,
    title_hint: str = "",
) -> str:
    used = _usable_rewrites(rewrites, faithfulness)
    out = [f"# {profile.name}", ""]
    contact = [x for x in (profile.email, profile.phone, profile.location) if x]
    contact += [f"{k}: {v}" for k, v in profile.links.items()]
    if contact:
        out += [" | ".join(contact), ""]
    if title_hint:
        out += [f"_Tailored for: {title_hint}_", ""]
    if profile.summary:
        out += ["## Summary", "", profile.summary, ""]
    if profile.skills:
        out += ["## Skills", ""]
        out += [f"- **{cat}**: {', '.join(items)}" for cat, items in profile.skills.items()]
        out.append("")
    for e in _ordered_experiences(profile):
        head = f"**{e.title}**, {e.org}"
        if _span(e):
            head += f" ({_span(e)})"
        out += [head, ""]
        out += [f"- {_bullet_text(b, used)}" for b in e.bullets]
        out.append("")
    return "\n".join(out)


_RESUME_CSS = """
@page { size: Letter; margin: 0.6in; }
* { box-sizing: border-box; }
body { font-family: -apple-system, "Helvetica Neue", Arial, sans-serif; font-size: 10.5pt;
  line-height: 1.35; color: #111; background: #fff; max-width: 7.3in; margin: 0 auto; padding: 0.4in 0; }
h1 { font-size: 20pt; margin: 0 0 2pt; }
h2 { font-size: 11pt; text-transform: uppercase; letter-spacing: 0.06em; border-bottom: 1px solid #333;
  margin: 12pt 0 4pt; padding-bottom: 1pt; }
.contact { color: #333; font-size: 9.5pt; }
.role { display: flex; justify-content: space-between; margin-top: 6pt; font-weight: 600; }
.role .when { font-weight: 400; color: #333; }
ul { margin: 2pt 0 0; padding-left: 16pt; }
li { margin: 1pt 0; }
a { color: inherit; }
.job { break-inside: avoid; }
@media print { body { padding: 0; } }
"""


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def _link(label: str, url: str) -> str:
    # Only http(s) URLs become anchors; anything else (javascript:, data:) is plain text.
    if url.lower().startswith(("http://", "https://")):
        return f'<a href="{_e(url)}">{_e(label)}</a>'
    return _e(f"{label}: {url}")


def render_resume_html(
    profile: Profile,
    rewrites: list[BulletRewrite],
    faithfulness: dict[str, FaithfulnessResult],
    *,
    title_hint: str,
) -> str:
    used = _usable_rewrites(rewrites, faithfulness)
    contact = [_e(x) for x in (profile.email, profile.phone, profile.location) if x]
    contact += [_link(k, v) for k, v in profile.links.items() if v]

    body: list[str] = [f"<h1>{_e(profile.name)}</h1>"]
    if contact:
        body.append(f'<div class="contact">{" &middot; ".join(contact)}</div>')
    if profile.summary:
        body += ["<h2>Summary</h2>", f"<p>{_e(profile.summary)}</p>"]
    if profile.skills:
        body.append("<h2>Skills</h2>")
        for cat, items in profile.skills.items():
            body.append(f"<div><strong>{_e(cat)}:</strong> {_e(', '.join(items))}</div>")
    section = ""
    for e in _ordered_experiences(profile):
        heading = "Education" if e.kind == "education" else "Experience"
        if heading != section:
            section = heading
            body.append(f"<h2>{heading}</h2>")
        body.append('<div class="job">')
        body.append(
            f'<div class="role"><span>{_e(e.title)}, {_e(e.org)}</span>'
            f'<span class="when">{_e(_span(e))}</span></div>'
        )
        if e.bullets:
            body.append("<ul>")
            body += [f"<li>{_e(_bullet_text(b, used))}</li>" for b in e.bullets]
            body.append("</ul>")
        body.append("</div>")

    return (
        "<!DOCTYPE html>\n"
        "<!-- Open in a browser → Print → Save as PDF -->\n"
        '<html lang="en"><head><meta charset="utf-8">\n'
        f"<title>{_e(profile.name)} - Resume ({_e(title_hint)})</title>\n"
        f"<style>{_RESUME_CSS}</style></head><body>\n"
        + "\n".join(body)
        + "\n</body></html>\n"
    )


# ------------------------------------------------------------------------- write


def write_packet(
    settings: Settings,
    packet: Packet,
    job: Job,
    company: Company | None,
    score: ScoreResult,
    profile: Profile,
) -> Path:
    """Write all packet files; returns the path of packet.md."""
    name = company.name if company else job.company_id
    folder = packet_dir(settings, name, job)
    folder.mkdir(parents=True, exist_ok=True)
    hint = f"{job.title} at {name}"
    rewrites = packet.bullets.rewrites
    files = {
        "packet.md": render_packet_markdown(packet, job, company, score, profile,
                                           latex_resume=settings.resume.latex),
        "resume.html": render_resume_html(profile, rewrites, packet.faithfulness, title_hint=hint),
        "resume.md": render_resume_markdown(profile, rewrites, packet.faithfulness, title_hint=hint),
        "packet.json": json.dumps(to_jsonable(packet), indent=2, ensure_ascii=False),
    }
    for fname, text in files.items():
        (folder / fname).write_text(text, encoding="utf-8")
    return folder / "packet.md"
