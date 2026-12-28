"""Add jobs by link: jobs the fetchers missed, added by the owner so the tool can apply to them.

Parsing (lines, CSV, URL -> ATS), the per-link read, the advisory notes and the background runner live here. Nothing
is ever dropped by a rule (the rules only leave notes), nothing is submitted, and the worker is never started from here:
a new job is simply Picked, and the normal engine takes it from there.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import secrets
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from . import checks
from .dashboard import _dedupe_url
from .models import AtsType, Company, Job, LinkStatus, Remote, Stage
from .textutil import slugify

log = logging.getLogger(__name__)

SOURCE = "manual_link"
MAX_LINES = 100
MAX_CSV_ROWS = 500
MAX_CSV_BYTES = 1_000_000
KEEP_JOBS = 5
UNREADABLE_NOTE = "Couldn't read the posting"

_ALIASES = {
    "url": "url", "link": "url", "job link": "url", "apply url": "url", "job url": "url", "apply link": "url",
    "company": "company", "employer": "company", "company name": "company",
    "title": "title", "role": "title", "job title": "title", "position": "title",
    "notes": "notes", "note": "notes", "location": "location",
}


class Busy(Exception):
    """A batch is already running."""


class InputError(ValueError):
    """The pasted text or file cannot be used; the message is shown to the owner."""


def source_group(source: str) -> tuple[str, str]:
    """(key, label) of where a job came from. Generic over sources, so the Discover filter needs no change for a new one."""
    s = (source or "").lower()
    if s == SOURCE:
        return "link", "Added by link"
    if "mail" in s or "alert" in s:
        return "email", "Email alert"
    return "sites", "Company career pages"


# ------------------------------------------------------------------------------------------------ input

def normalize_url(raw: str) -> str | None:
    """A clean public http(s) address (scheme required), or None."""
    url = (raw or "").strip().strip("<>\"'")
    if not re.match(r"^https?://", url, re.I):
        return None
    url = url.split("#", 1)[0]
    return checks.clean_url(url)


def parse_lines(text: str) -> list[dict]:
    """One link per line. Blank lines are skipped. Rows: {n, url, raw, error}."""
    lines = [ln.strip() for ln in (text or "").replace("\r", "\n").split("\n") if ln.strip()]
    if len(lines) > MAX_LINES:
        raise InputError(f"Add at most {MAX_LINES} links at a time.")
    rows = []
    for i, ln in enumerate(lines, 1):
        url = normalize_url(ln)
        rows.append({"n": i, "url": url or "", "raw": ln[:200], "company": "", "title": "", "notes": "", "location": "",
                     "error": "" if url else "Not a web link (it must start with http:// or https://)"})
    return rows


def parse_csv(text: str) -> list[dict]:
    """A CSV with a header row. Needs a url/link column; company, title/role, notes, location are optional."""
    if len((text or "").encode("utf-8", "ignore")) > MAX_CSV_BYTES:
        raise InputError("That file is over 1 MB. Split it into smaller files.")
    text = (text or "").lstrip("﻿")
    if not text.strip():
        raise InputError("That file is empty.")
    try:
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(io.StringIO(text, newline=""), dialect))
    except csv.Error:
        raise InputError("That file could not be read as a CSV.") from None
    rows = [r for r in rows if any((c or "").strip() for c in r)]
    if not rows:
        raise InputError("That file is empty.")
    header = [" ".join((c or "").lstrip("﻿").split()).lower() for c in rows[0]]
    cols: dict[str, int] = {}
    for i, h in enumerate(header):
        key = _ALIASES.get(h)
        if key and key not in cols:
            cols[key] = i
    if "url" not in cols:
        raise InputError("The file needs a header row with a url or link column (url, link, job link or apply url).")
    body = rows[1:]
    if len(body) > MAX_CSV_ROWS:
        raise InputError(f"That file has {len(body)} rows. Add at most {MAX_CSV_ROWS} at a time.")
    out = []
    for i, r in enumerate(body, 1):
        def cell(k: str) -> str:
            j = cols.get(k)
            return " ".join((r[j] if j is not None and j < len(r) else "").split())[:300]
        raw = cell("url")
        url = normalize_url(raw)
        out.append({"n": i, "url": url or "", "raw": raw[:200], "company": cell("company")[:80], "title": cell("title")[:200],
                    "notes": cell("notes")[:300], "location": cell("location")[:120],
                    "error": "" if url else ("No link on this row" if not raw else "Not a web link (it must start with http:// or https://)")})
    return out


# ------------------------------------------------------------------------------------------------ ATS from a URL

@dataclass(frozen=True)
class LinkInfo:
    ats: AtsType = AtsType.UNKNOWN
    cfg: dict = field(default_factory=dict)
    ats_id: str = ""

    @property
    def scope(self) -> str:
        return str(self.cfg.get("token") or self.cfg.get("tenant") or "").lower()

    @property
    def ats_key(self) -> str:
        return f"{self.ats.value}:{self.scope}:{self.ats_id}" if self.ats_id else ""


_LOCALE = re.compile(r"^[a-z]{2}-[A-Za-z]{2,4}$")


def parse_link(url: str) -> LinkInfo:
    """Which ATS a posting link is on, its config and its job id there. No network."""
    from .discovery.detect import detect_from_url

    try:
        parts = urlsplit(url)
    except ValueError:
        return LinkInfo()
    host = (parts.hostname or "").lower()
    segs = [s for s in parts.path.split("/") if s]
    q = parse_qs(parts.query)
    ats, cfg = detect_from_url(url)
    ats_id = ""
    if ats == AtsType.GREENHOUSE:
        if len(segs) >= 3 and segs[1] == "jobs":
            ats_id = segs[2]
        elif (q.get("gh_jid") or [""])[0]:
            ats_id = q["gh_jid"][0]
        elif segs and segs[0] == "embed":
            ats_id = (q.get("token") or [""])[0]
        ats_id = re.sub(r"\D", "", ats_id) and ats_id
    elif ats == AtsType.LEVER:
        ats_id = segs[1] if len(segs) >= 2 else ""
    elif ats == AtsType.ASHBY:
        ats_id = segs[1] if len(segs) >= 2 else ""
    elif ats == AtsType.SMARTRECRUITERS:
        ats_id = segs[1].split("-")[0] if len(segs) >= 2 else ""
    elif ats == AtsType.WORKABLE:
        ats_id = segs[2] if len(segs) >= 3 and segs[1] == "j" else ""
    elif ats == AtsType.WORKDAY:
        if "job" in segs:
            tail = segs[segs.index("job"):]
            if tail and tail[-1].lower() == "apply":
                tail = tail[:-1]
            ats_id = "/" + "/".join(tail)
    elif host == "jobs.dayforcehcm.com":
        s = segs[1:] if segs and _LOCALE.match(segs[0]) else segs
        if len(s) >= 4 and s[2] == "jobs":
            return LinkInfo(AtsType.DAYFORCE, {"tenant": s[0], "site": s[1], "locale": segs[0] if s is not segs else "en-US"}, s[3])
        if len(s) >= 2:
            return LinkInfo(AtsType.DAYFORCE, {"tenant": s[0], "site": s[1]}, "")
    elif re.fullmatch(r"recruiting\d*\.ultipro\.(ca|com)", host):
        low = [s.lower() for s in segs]
        if len(segs) >= 3 and low[1] == "jobboard":
            oid = (q.get("opportunityId") or q.get("opportunityid") or [""])[0]
            return LinkInfo(AtsType.ULTIPRO, {"host": host, "tenant": segs[0], "board": segs[2]}, oid)
    elif host.endswith(".oraclecloud.com") and re.search(r"hcmui/candidateexperience", parts.path, re.I):
        low = [s.lower() for s in segs]
        if "sites" in low and low.index("sites") + 1 < len(segs):
            site = segs[low.index("sites") + 1]
            jid = segs[low.index("job") + 1] if "job" in low and low.index("job") + 1 < len(segs) else ""
            return LinkInfo(AtsType.ORACLE_HCM, {"host": host, "site": site}, jid)
    return LinkInfo(ats, dict(cfg), ats_id)


def title_from_url(url: str) -> str:
    """A rough title from the last path words of a posting link ('' when nothing readable)."""
    segs = [s for s in urlsplit(url).path.split("/") if s]
    for seg in reversed(segs):
        if seg.lower() in ("apply", "job", "jobs", "details"):
            continue
        seg = re.sub(r"[_-]\(?(JR|R|REQ)?-?\d[\w-]*$", "", seg, flags=re.I)
        words = re.sub(r"[-_+]+", " ", seg).strip()
        if re.fullmatch(r"[\w\s]{4,}", words) and not re.fullmatch(r"[\da-f -]{8,}", words, re.I) and re.search(r"[A-Za-z]{3}", words):
            return words.title()[:120]
    return ""


# ------------------------------------------------------------------------------------------------ the read

@dataclass
class Posting:
    title: str = ""
    location: str = ""
    description: str = ""
    posted_at: str = ""
    apply_url: str = ""
    url: str = ""
    closes_at: str = ""
    employment_type: str = ""
    remote: Remote = Remote.UNKNOWN
    company_name: str = ""

    @property
    def readable(self) -> bool:
        return bool(self.description.strip())


_ENRICH_ONLY = (AtsType.WORKDAY, AtsType.SMARTRECRUITERS, AtsType.WORKABLE, AtsType.ULTIPRO, AtsType.ORACLE_HCM)
_BOARD_READ = (AtsType.GREENHOUSE, AtsType.LEVER, AtsType.ASHBY, AtsType.DAYFORCE)


def _fetcher_for(ats: AtsType):
    from .fetchers.registry import get_fetcher

    f = get_fetcher(ats)
    if f is not None and ats in (AtsType.UNKNOWN, AtsType.NONE, AtsType.OTHER_ATS):
        return None
    if f is not None:
        return f
    names = {AtsType.ULTIPRO: ("ultipro", "UltiProFetcher"), AtsType.ORACLE_HCM: ("oracle_hcm", "OracleHcmFetcher"),
             AtsType.DAYFORCE: ("dayforce", "DayforceFetcher")}
    if ats in names:
        try:
            import importlib

            mod, cls = names[ats]
            return getattr(importlib.import_module(f"{__package__}.fetchers.{mod}"), cls)()
        except Exception:  # noqa: BLE001
            return None
    return None


class PostingReader:
    """The default reader: the existing per-ATS fetchers and enrich, then the page's own JSON-LD. Never raises.
    A board is fetched once per company per batch (a cache), so twenty links on one board cost one fetch."""

    def __init__(self, http) -> None:
        self.http = http
        self._boards: dict[str, list[Job]] = {}

    def __call__(self, url: str, info: LinkInfo, hint: dict) -> Posting:
        out = Posting(url=url, apply_url=url)
        title_hint = hint.get("title") or title_from_url(url)
        try:
            self._via_ats(url, info, title_hint, out)
        except Exception as e:  # noqa: BLE001 - an unreadable posting is a normal result, not an error
            log.info("link read (ats) failed: %s", type(e).__name__)
        if not out.readable:
            try:
                self._via_page(url, out)
            except Exception as e:  # noqa: BLE001
                log.info("link read (page) failed: %s", type(e).__name__)
        return out

    def _via_ats(self, url: str, info: LinkInfo, title_hint: str, out: Posting) -> None:
        f = _fetcher_for(info.ats)
        if f is None or not info.ats_id:
            return
        company = Company(company_id="link-read", name=title_hint or "link", ats_type=info.ats, ats_config=dict(info.cfg))
        job = None
        if info.ats in _BOARD_READ:
            key = f"{info.ats.value}:{sorted(info.cfg.items())}"
            if key not in self._boards:
                self._boards[key] = list(f.fetch(company, self.http, search_terms=[]))
            job = next((j for j in self._boards[key] if j.source_job_id == info.ats_id), None)
        if job is None and info.ats in _ENRICH_ONLY and hasattr(f, "enrich"):
            stub = Job(job_id="link-read", company_id="link-read", source=info.ats.value, source_job_id=info.ats_id,
                       title=title_hint or "Role", url=url, apply_url=url)
            job = f.enrich(stub, company, self.http)
            if not title_hint:
                job = replace(job, title="")
        if job is None:
            return
        if not job.description_text.strip() and hasattr(f, "enrich") and info.ats in _BOARD_READ:
            job = f.enrich(job, company, self.http)
        out.title, out.location = job.title if job.title != "Role" else "", job.location
        out.description, out.posted_at = job.description_text, job.posted_at
        out.closes_at, out.employment_type, out.remote = job.closes_at, job.employment_type, job.remote
        out.url = job.url or url
        out.apply_url = job.apply_url or job.url or url

    def _via_page(self, url: str, out: Posting) -> None:
        from .fetchers import jsonld

        resp = self.http.get(url, max_bytes=jsonld.MAX_BYTES)
        if not resp.ok:  # a login wall or a bot block: simply not readable
            return
        html_text = resp.text()
        stub = Company(company_id="link-read", name="link")
        jobs: dict[str, Job] = {}
        jsonld._collect(stub, jsonld._scan(html_text), resp.url or url, jobs)
        job = next(iter(jobs.values()), None)
        if job is not None:
            out.title = out.title or job.title
            out.location = out.location or job.location
            out.description = job.description_text
            out.posted_at = out.posted_at or job.posted_at
            out.employment_type = out.employment_type or job.employment_type
            out.remote = job.remote
        elif not out.title:
            m = re.search(r"<title[^>]*>(.*?)</title>", html_text[:200_000], re.I | re.S)
            if m:
                import html as _html
                out.title = " ".join(_html.unescape(m.group(1)).split())[:160]


# ------------------------------------------------------------------------------------------------ advisory notes

def advisory_warnings(job: Job, criteria, *, now: datetime | None = None) -> list[str]:
    """Plain short notes from the rules. Advisory only: nothing here ever blocks or drops a job."""
    from .pipeline import filter as flt

    now = now or datetime.now(timezone.utc)
    notes: list[str] = []
    if not job.description_text.strip():
        return ["No description read"]
    try:
        years, plus, _w = flt.required_years_info(job.title + "\n" + job.description_text)
        limit = getattr(criteria, "max_required_years", 0)
        if flt.exceeds(years, plus, limit):
            notes.append(f"Asks {years}{'+' if plus else ''} years")
        loc = flt.location_status(job, criteria)
        if loc == "provisional":
            notes.append("Location unclear")
        elif loc == "out":
            notes.append("Location may be outside Canada")
        _stage, reason = flt.evaluate(job, criteria, now=now)
        code = flt.reason_code(reason, criteria) if reason else ""
        if code == "NOT_TECHNICAL":
            notes.append("Not technical?")
        elif code in ("STUDENT_ONLY",):
            notes.append("Students only?")
        elif code in ("TITLE_NOT_INCLUDED", "TITLE_EXCLUDED"):
            notes.append("Title not on your list")
        notes += [n[:1].upper() + n[1:] for n in flt.stretch_flags(job) if n != "Internship"]
    except Exception as e:  # noqa: BLE001 - advice is best effort
        log.info("advisory failed: %s", type(e).__name__)
    return list(dict.fromkeys(notes))[:6]


# ------------------------------------------------------------------------------------------------ existing jobs

class Index:
    """What is already on the board: by normalised URL and by ATS job id."""

    def __init__(self, db) -> None:
        self.by_url: dict[str, str] = {}
        self.by_key: dict[str, str] = {}
        cfgs = {c.company_id: c for c in db.list_companies(active_only=False)}
        for r in db.conn.execute("SELECT job_id, company_id, source, source_job_id, url, apply_url FROM jobs"):
            for u in (r["url"], r["apply_url"]):
                n = _dedupe_url(u or "")
                if n:
                    self.by_url.setdefault(n, r["job_id"])
            c = cfgs.get(r["company_id"])
            cfg = c.ats_config if c else {}
            scope = str(cfg.get("token") or cfg.get("tenant") or "").lower()
            if r["source"] != SOURCE and r["source_job_id"]:
                self.by_key.setdefault(f"{r['source']}:{scope}:{r['source_job_id']}", r["job_id"])
        for jid, la in db.link_adds().items():
            if la["norm_url"]:
                self.by_url.setdefault(la["norm_url"], jid)
            if la["ats_key"]:
                self.by_key.setdefault(la["ats_key"], jid)

    def find(self, norm: str, info: LinkInfo) -> str:
        return self.by_url.get(norm) or (self.by_key.get(info.ats_key) if info.ats_key else "") or ""

    def add(self, norm: str, info: LinkInfo, job_id: str) -> None:
        if norm:
            self.by_url[norm] = job_id
        if info.ats_key:
            self.by_key[info.ats_key] = job_id


def _company_for(db, name: str, info: LinkInfo, url: str, companies: list[Company]) -> Company:
    from .sheets.dedupe import name_key

    if info.scope:
        for c in companies:
            if c.ats_type == info.ats and str(c.ats_config.get("token") or c.ats_config.get("tenant") or "").lower() == info.scope:
                return c
    nk = name_key(name) if name else ""
    if nk:
        for c in companies:
            if name_key(c.name) == nk:
                return c
    if not name:
        host = (urlsplit(url).hostname or "").lower()
        base = info.scope or re.sub(r"^(www|jobs|careers|apply)\.", "", host).split(".")[0]
        name = base.replace("-", " ").replace("_", " ").title() or "Unknown company"
    name = checks.clean_name(name) or "Unknown company"
    cid = slugify(name)
    taken = {c.company_id for c in companies}
    if cid in taken:
        cid = f"{cid}-link"
    co = Company(company_id=cid, name=name, ats_type=info.ats if info.ats not in (AtsType.OTHER_ATS,) else AtsType.UNKNOWN,
                 ats_config=dict(info.cfg), link_status=LinkStatus.UNCHECKED, source="Added by link", active=False)
    db.upsert_company(co)
    companies.append(co)
    return co


# ------------------------------------------------------------------------------------------------ the runner

def progress_line(job: dict) -> str:
    n = job["total"]
    # an unreadable link is still added to Picked (with a note), so it counts in "added" and the line adds up
    parts = [f"{job['added'] + job['unreadable']} added"]
    if job["unreadable"]:
        parts[0] += f" ({job['unreadable']} couldn't be read: added with a note)"
    if job["duplicate"]:
        parts.append(f"{job['duplicate']} already on board")
    if job["invalid"]:
        parts.append(f"{job['invalid']} not usable")
    verb = "Adding" if job["state"] == "running" else "Added"
    return f"{verb} {n} link{'' if n == 1 else 's'}: " + ", ".join(parts)


class LinkRunner:
    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.latest = ""
        self._lock = threading.Lock()

    def start(self, settings, open_db, criteria, reader_factory, rows: list[dict]) -> str:
        """``reader_factory()`` returns a reader ``(url, info, hint) -> Posting``. Returns the batch id at once."""
        with self._lock:
            if any(j["state"] != "done" for j in self.jobs.values()):
                raise Busy()
            jid = secrets.token_hex(6)
            results = [{"n": r["n"], "url": r["url"], "raw": r.get("raw", ""), "status": "invalid" if r["error"] else "waiting",
                        "message": r["error"], "company": r.get("company", ""), "title": r.get("title", ""), "ref": "",
                        "warnings": [], "pickable": False, "in_apps": False} for r in rows]
            job = {"id": jid, "state": "running", "total": len(rows), "done": 0, "added": 0, "duplicate": 0, "unreadable": 0,
                   "invalid": sum(1 for r in rows if r["error"]), "results": results}
            self.jobs[jid] = job
            self.latest = jid
            old = [k for k in self.jobs if k != jid]
            while len(self.jobs) > KEEP_JOBS and old:
                self.jobs.pop(old.pop(0), None)
        threading.Thread(target=self._run, args=(job, settings, open_db, criteria, reader_factory, rows),
                         name="link-add", daemon=True).start()
        return jid

    def _run(self, job, settings, open_db, criteria, reader_factory, rows) -> None:
        try:
            db = open_db()
            try:
                reader = reader_factory()
                index = Index(db)
                companies = db.list_companies(active_only=False)
                for row, res in zip(rows, job["results"]):
                    if row["error"]:
                        with self._lock:
                            job["done"] += 1
                        continue
                    try:
                        self._one(job, db, settings, criteria, reader, index, companies, row, res)
                    except Exception as e:  # noqa: BLE001 - one bad link never stops the batch
                        log.warning("link add failed: %s", type(e).__name__)
                        res.update(status="invalid", message="Couldn't add this one. Try it again on its own.")
                        with self._lock:
                            job["invalid"] += 1
                    with self._lock:
                        job["done"] += 1
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001
            log.warning("link batch stopped: %s", type(e).__name__)
            job["error"] = "The app hit a problem part-way. What was added is safe: reload and check the list."
        finally:
            with self._lock:
                job["state"] = "done"

    def _one(self, batch, db, settings, criteria, reader, index: Index, companies, row, res) -> None:
        from .web import board

        url = row["url"]
        norm = _dedupe_url(url)
        info = parse_link(url)
        dup = index.find(norm, info)
        if dup:
            st = db.get_job(dup)
            status = board.status_map(db).get(dup, (board.NEW, ""))[0]
            res.update(status="duplicate", ref=board.job_ref(dup), message="Already on your board",
                       company=(db.get_company(st.job.company_id).name if st and db.get_company(st.job.company_id) else res["company"]),
                       title=st.job.title if st else res["title"],
                       pickable=status in board.PICKABLE and dup not in db.hidden_ids(), in_apps=status not in board.PICKABLE,
                       board_status=board.label(status))
            with self._lock:
                batch["duplicate"] += 1
            return
        post = reader(url, info, {"title": row.get("title", ""), "company": row.get("company", "")})
        title = " ".join((post.title or row.get("title") or title_from_url(url) or "Untitled role").split())[:200]
        location = post.location or row.get("location", "")
        co = _company_for(db, row.get("company") or post.company_name, info, url, companies)
        sid = info.ats_id or hashlib.sha1(norm.encode()).hexdigest()[:16]
        job = Job(job_id=Job.make_id(co.company_id, SOURCE, sid), company_id=co.company_id, source=SOURCE, source_job_id=sid,
                  title=title, location=location, remote=post.remote, url=post.url or url, apply_url=post.apply_url or url,
                  posted_at=post.posted_at, description_text=post.description, employment_type=post.employment_type,
                  closes_at=post.closes_at)
        db.upsert_seen_jobs([job])
        db.set_stage(job.job_id, Stage.PASSED_FILTER)  # advisory: the stage never reflects the rules
        warns = advisory_warnings(job, criteria) if post.readable else []
        if not post.readable:
            warns = [UNREADABLE_NOTE]
        db.save_link_add(job.job_id, url=url, norm_url=norm, ats_key=info.ats_key, readable=post.readable, warnings=warns,
                         notes=row.get("notes", ""))
        index.add(norm, info, job.job_id)
        ref = board.job_ref(job.job_id)
        accepted, _refused = board.select_refs(db, settings, criteria, [ref])
        if not accepted:  # e.g. no description: the same pick, recorded directly
            db.select_job(job.job_id, message=UNREADABLE_NOTE if not post.readable else "")
        counter = "added" if post.readable else "unreadable"
        res.update(status="added" if post.readable else "unreadable", ref=ref, company=co.name, title=title, warnings=warns,
                   message="Added to Picked" if post.readable else UNREADABLE_NOTE + ". Added to Picked anyway.")
        with self._lock:
            batch[counter] += 1

    def status(self, jid: str = "") -> dict | None:
        with self._lock:
            job = self.jobs.get(jid or self.latest)
            if job is None:
                return None
            out = {k: job[k] for k in ("id", "state", "total", "done", "added", "duplicate", "unreadable", "invalid")}
            out["results"] = [dict(r) for r in job["results"]]
            out["line"] = progress_line(job)
            out["error"] = job.get("error", "")
            return out


def default_reader_factory(settings):
    """A factory for the real reader: one paced HttpClient for the whole batch."""
    def make():
        from .net import HttpClient

        h = settings.http
        return PostingReader(HttpClient(timeout=h.timeout, retries=1, min_interval_per_host=max(1.0, h.min_interval_per_host)))
    return make
