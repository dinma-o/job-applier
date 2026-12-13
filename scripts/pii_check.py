#!/usr/bin/env python3
"""Strict personal-data and secret checker shared by the git hooks (stdlib only).

    python3 scripts/pii_check.py --staged                 # pre-commit: staged names + added lines
    python3 scripts/pii_check.py --pre-push [name url]    # pre-push: reads git's stdin ref lines
    python3 scripts/pii_check.py --audit                  # every tracked/staged file, full content

The goal is that nothing personal ever leaves this machine in a pushed commit, message, author field,
file name or file content. Reports contain ONLY `file[:line]: category` (plus a short commit sha for
history findings); never the matched text and never your values. Exit code 1 on any finding and on any
crash (fail closed); 0 when clean. Output goes to stderr.

Per-machine allowances live in the UNTRACKED file `.git/pii-allow.txt`: one exact term per line (skips
that employer/school/handle/IP/email match), or `identity: Name <email>` to permit another git identity.

Limits: `git commit --no-verify` and `git push --no-verify` skip hooks and cannot be prevented from here.
Pushing is never done by this tool; history is never rewritten for you.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

MAX_TEXT = 1_000_000
MAX_REPORT = 60
PLACEHOLDER_IDENTITY = ("job-applier", "noreply@job-applier.invalid")
ZERO = "0" * 40

BLOCKED_PATHS = [  # whole files that must never be committed, wherever they appear
    (r"(^|/)\.env$", "secrets file"),
    (r"(^|/)profile\.toml$", "personal profile"),
    (r"(^|/)answer_bank\.csv$", "learned personal answers"),
    (r"(^|/)writing_guidance\.md$", "personal writing notes"),
    (r"^data/", "database, browser profile or company data"),
    (r"^resume/", "named resumes and cover notes"),
    (r"^docs/", "personal working documents"),
    (r"(^|/)browser-profile/", "browser profile (login cookies)"),
    (r"(^|/)\.claude/", "local assistant settings"),
    (r"^jobs-checker-mac/", "unreviewed side project"),
    (r"\.bak[^/]*$", "backup copy"),
    (r"\.(pdf|db|sqlite3?|xlsx|pem|key|p12|docx?|odt|rtf|pages)$", "binary or key file"),
]
SECRET_SHAPES = [  # things that look like credentials, whoever they belong to
    (r"AIza[0-9A-Za-z_\-]{30,}", "Google API key"),
    (r"sk-[A-Za-z0-9_\-]{20,}", "API secret key"),
    (r"AKIA[0-9A-Z]{16}", "AWS access key"),
    (r"gh[pousr]_[A-Za-z0-9]{30,}", "GitHub token"),
    (r"xox[baprs]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key"),
    (r"(?i)\b(api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*['\"][^'\"\s]{12,}['\"]", "credential assignment"),
]

GENERIC_VALUES = {"portfolio", "linkedin", "github", "website", "canada", "name"}
GENERIC_USERS = {"example", "you", "user", "users", "name", "yourname", "your-name", "username", "alex", "me",
                 "shared", "runner", "ubuntu", "admin", "guest", "test", "foo", "root", "deploy"}
GENERIC_HANDLES = {"example", "your-username", "yourname", "your_username", "yourusername", "username", "you",
                   "user", "your-name", "name", "github"}
COMMON_WORDS = {"freelance", "independent", "confidential", "consulting", "company", "university", "college",
                "school", "group", "solutions", "technologies", "systems", "services", "software", "digital",
                "global", "national", "canada", "canadian", "remote", "limited", "institute", "department",
                "general", "american", "international", "associates", "partners", "studio", "studios", "labs",
                "self-employed", "selfemployed", "startup", "contractor", "agency", "bank", "health", "city",
                "town", "state", "federal", "provincial", "public", "private", "open", "source", "project"}
FAKE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")
FAKE_EMAIL_SUFFIXES = (".invalid", ".test", ".localhost", ".example")  # all reserved by RFC 2606
FILE_EXT_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "ts", "json", "woff", "woff2", "ico", "py"}
DOC_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.([A-Za-z]{2,}))(?![\w-])")
PHONE_RE = re.compile(r"(?<![\w.-])(?:\+?1[-. ]?)?(?:\(([2-9]\d{2})\)\s?|([2-9]\d{2})[-. ])([2-9]\d{2})[-. ]?\d{4}(?![\w-])")
PHONE_RUN_RE = re.compile(r"(?<![\w.])[2-9]\d{9}(?!\w)")
HOME_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._-]+)")
IPV4_RE = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?!\w|\.\d)")
VERSION_BEFORE_RE = re.compile(r"(?i)(?:\bv|version|\bver|==|~=|>=|<=|[<>=])\s*$")
URL_CRED_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@'\"]+:[^/\s@'\"]+@", re.I)
URL_TOKEN_RE = re.compile(r"[?&;][A-Za-z_]*(?:token|key|secret|password|passwd|sig|auth)[A-Za-z_]*=([^&\s'\"#]{12,})", re.I)
PROFILE_URL_RE = re.compile(r"(?i)(?:github\.com|gitlab\.com)/([A-Za-z0-9_.-]+)|linkedin\.com/(?:in|pub)/([A-Za-z0-9_%.-]+)")
DOB_CONTEXT_RE = re.compile(r"(?i)\b(birth|born|dob|sin|ssn|social insurance|social security)\b")
DOB_SHAPE_RE = re.compile(
    r"\b(?:(?:19|20)\d\d[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.](?:19|20)\d\d"
    r"|\d{3}-\d{2}-\d{4}|\d{3} \d{3} \d{3}|\d{9})\b"
    r"|(?i:\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2}(?:st|nd|rd|th)?,? (?:19|20)\d\d\b)")


class Ctx:
    """Everything the line rules need: this machine's own values, employer terms, allowances."""

    def __init__(self, root: Path):
        self.root = root
        self.values = []        # (category, value) pairs from profile.toml and .env
        self.employer = []      # (compiled regex, lowercase term)
        self.allow_terms = set()
        self.allow_ids = set()
        self.user_terms = []
        self._load_allow()
        self._load_profile()
        self._load_env()
        self._load_user()

    def _read(self, rel):
        try:
            return (self.root / rel).read_text(errors="ignore")
        except OSError:
            return ""

    def _load_allow(self):
        raw = git(["rev-parse", "--git-path", "pii-allow.txt"], cwd=self.root).decode().strip()
        path = Path(raw) if os.path.isabs(raw) else self.root / raw
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            return
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"(?i)identity:\s*(.+?)\s*<([^>]+)>\s*$", line)
            if m:
                self.allow_ids.add((m.group(1).strip(), m.group(2).strip().lower()))
            else:
                self.allow_terms.add(line.lower())

    def _add_employer(self, raw):
        org = re.sub(r"\([^)]*\)", " ", raw).strip()
        cands = []
        if len(org) >= 4 and org.lower() not in COMMON_WORDS:
            cands.append(org)
        first = re.split(r"[\s,/&-]+", org)[0] if org else ""
        if len(first) >= 5 and first.isalpha() and first.lower() not in COMMON_WORDS:
            cands.append(first)
        for term in cands:
            low = term.lower()
            if low in self.allow_terms:
                continue
            self.employer.append((re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.I), low))

    def _load_profile(self):
        section = ""
        for raw in self._read("config/profile.toml").splitlines():
            line = raw.strip()
            if line.startswith("["):
                section = line.strip("[]").strip()
                continue
            m = re.match(r'([A-Za-z_]+)\s*=\s*"([^"\n]+)"', line)
            if not m:
                continue
            k, val = m.group(1).lower(), m.group(2).strip()
            if section == "experiences" and k == "org":
                self._add_employer(val)
            if k in ("school", "university", "college", "institution", "school_name"):
                self._add_employer(val)
            if len(val) < 4:
                continue
            if section == "" and k in ("name", "email", "phone", "location"):
                self.values.append((k, val))
                if k == "name":
                    self.values += [("name part", p) for p in re.split(r"[\s-]+", val) if len(p) >= 5]
                if k == "email" and "@" in val:
                    self.values.append(("email name", val.split("@")[0]))
                if k == "phone" and len(re.sub(r"\D", "", val)) >= 10:
                    d = re.sub(r"\D", "", val)[-10:]
                    self.values += [("phone", d), ("phone", f"{d[:3]}-{d[3:6]}-{d[6:]}")]
            elif section == "links":
                self.values += [("link " + k, val), ("link handle", val.rstrip("/").split("/")[-1])]
            elif section == "fixed_answers" and re.search(r"address|postal|zip|birth|dob|gpa|street", k):
                self.values.append((k, val))

    def _load_env(self):
        for line in self._read(".env").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                val = line.split("=", 1)[1].strip().strip("'\"")
                if len(val) >= 8:
                    self.values.append(("secret from .env", val))
        self.values = [(c, v) for c, v in self.values if v.lower() not in GENERIC_VALUES]
        self.values = [(c, v.lower()) for c, v in self.values]

    def _load_user(self):
        names = set()
        try:
            names.add(getpass.getuser())
        except Exception:
            pass
        names.add(Path.home().name)
        for n in names:
            if len(n) >= 3 and n.lower() not in GENERIC_USERS:
                self.user_terms.append(re.compile(r"(?<![A-Za-z0-9])" + re.escape(n) + r"(?![A-Za-z0-9])", re.I))

    def allowed(self, s):
        return s.lower() in self.allow_terms


def git(args, cwd=None, check=True, inp=None):
    r = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=cwd, input=inp,
                       capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError("git " + args[0] + " failed")
    return r.stdout


def is_lenient(path):
    """tests/ and samples/ may hold fake data: relax the shape rules, never the own-value/secret/identity ones."""
    return path.startswith(("tests/", "samples/"))


def scan_line(text, path, ctx):
    """Return the set of category strings found in one line. Never returns matched text."""
    cats = []
    if len(text) > 100_000:
        text = text[:100_000]
    low = text.lower()
    for cat, val in ctx.values:
        if val in low:
            cats.append(f"contains your {cat}")
            break
    for pattern, why in SECRET_SHAPES:
        if why == "credential assignment" and path.startswith("tests/"):
            continue  # test constants standing in for secrets; real key shapes are still checked everywhere
        if re.search(pattern, text):
            cats.append(f"looks like a {why}")
    for rx, term in ctx.employer:
        if rx.search(text):
            cats.append("your employer or school")
            break
    for rx in ctx.user_terms:
        if rx.search(text):
            cats.append("this machine's OS username")
            break
    if "@" in text:
        for m in EMAIL_RE.finditer(text):
            dom, tld = m.group(1).lower(), m.group(2).lower()
            if dom in FAKE_EMAIL_DOMAINS or dom.endswith(FAKE_EMAIL_SUFFIXES) or any(dom.endswith("." + d) for d in FAKE_EMAIL_DOMAINS):
                continue
            if tld in FILE_EXT_TLDS or ctx.allowed(m.group(0)):
                continue
            cats.append("email address")
            break
    if re.search(r"\d{3}", text):
        hit = False
        for m in PHONE_RE.finditer(text):
            if m.group(3) != "555":
                hit = True
        for m in PHONE_RUN_RE.finditer(text):
            if m.group(0)[3:6] != "555":
                hit = True
        if hit:
            cats.append("phone number")
    if "/Users/" in text or "/home/" in text:
        if not is_lenient(path):
            for m in HOME_RE.finditer(text):
                name = m.group(1).lower()
                if name not in GENERIC_USERS and not ctx.allowed(name):
                    cats.append("absolute home-directory path (reveals OS username)")
                    break
    if not is_lenient(path):
        if re.search(r"\d\.\d{1,3}\.\d{1,3}\.\d", text):
            for m in IPV4_RE.finditer(text):
                ip = m.group(1)
                octs = [int(x) for x in ip.split(".")]
                if any(o > 255 for o in octs) or ip in ("127.0.0.1", "0.0.0.0") or ip.startswith(DOC_NETS):
                    continue
                if octs[0] == 255 or VERSION_BEFORE_RE.search(text[max(0, m.start() - 12):m.start()]) or ctx.allowed(ip):
                    continue
                cats.append("IP address")
                break
        if "://" in text or "=" in text:
            if URL_CRED_RE.search(text):
                cats.append("URL with embedded credentials")
            for m in URL_TOKEN_RE.finditer(text):
                v = m.group(1)
                if not re.match(r"[<{$%]", v) and not re.search(r"(?i)xxx|your|example|placeholder", v):
                    cats.append("URL with token/key value")
                    break
        if "github.com" in low or "gitlab.com" in low or "linkedin.com" in low:
            for m in PROFILE_URL_RE.finditer(text):
                handle = (m.group(1) or m.group(2) or "").lower()
                if handle in GENERIC_HANDLES or ctx.allowed(handle) or ctx.allowed(m.group(0)):
                    continue
                cats.append("GitHub/LinkedIn profile URL")
                break
        if DOB_CONTEXT_RE.search(text) and DOB_SHAPE_RE.search(text):
            cats.append("date of birth or SIN/SSN shape")
    return list(dict.fromkeys(cats))


def scan_text(text, path, ctx):
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        for cat in scan_line(line, path, ctx):
            out.append((i, cat))
    return out


def path_problems(path, ctx):
    cats = []
    if not (path.startswith("samples/") and path.endswith(".xlsx")):
        for pattern, why in BLOCKED_PATHS:
            if re.search(pattern, path):
                cats.append(why)
    if scan_line(path, "", ctx):
        cats.append("personal data in file name")
    return cats


def identity_problem(name, email, ctx):
    pair = (name.strip(), email.strip().lower())
    if pair == PLACEHOLDER_IDENTITY or pair in ctx.allow_ids:
        return None
    return "git identity is not the placeholder (set user.name/user.email locally)"


def parse_added(diff_text):
    """Yield (path, new line number, text) for each added line of a unified diff."""
    path, ln = None, 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            p = line[4:].split("\t")[0]
            path = None if p == "/dev/null" else (p[2:] if p.startswith("b/") else p)
        elif line.startswith("@@"):
            m = re.match(r"@@ -\S+ \+(\d+)", line)
            ln = int(m.group(1)) if m else 0
        elif line.startswith("+") and path is not None:
            yield path, ln, line[1:]
            ln += 1


class Report:
    def __init__(self):
        self.items = []   # (prefix, path, line, category)

    def add(self, path, cat, line=0, prefix=""):
        self.items.append((prefix, path, line, cat))

    def render(self, ctx):
        seen, lines = set(), []
        for prefix, path, line, cat in self.items:
            key = (prefix, path, line, cat)
            if key in seen:
                continue
            seen.add(key)
            shown = path
            if path and scan_line(path, "", ctx):  # the name itself is personal: do not echo it
                shown = "<name withheld " + hashlib.sha1(path.encode()).hexdigest()[:8] + ">"
            lines.append(f"{prefix}{shown}{':' + str(line) if line else ''}: {cat}")
        return lines

    def __bool__(self):
        return bool(self.items)


class BatchReader:
    """One long-lived `git cat-file --batch` so reading thousands of blobs stays fast."""

    def __init__(self, root):
        self.p = subprocess.Popen(["git", "cat-file", "--batch"], cwd=root, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE)

    def blob(self, sha):
        """Return bytes, or None when larger than MAX_TEXT."""
        self.p.stdin.write(sha.encode() + b"\n")
        self.p.stdin.flush()
        header = self.p.stdout.readline().split()
        if len(header) != 3:
            raise RuntimeError("cat-file could not read an object")
        size = int(header[2])
        data = self.p.stdout.read(size)
        self.p.stdout.read(1)
        return None if size > MAX_TEXT else data

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


def scan_blob(data, path, ctx, report, prefix=""):
    if data is None or b"\0" in data[:8000]:
        return  # huge or binary: path rules only
    for ln, cat in scan_text(data.decode("utf-8", errors="replace"), path, ctx):
        report.add(path, cat, ln, prefix)


def check_added(diff_text, ctx, report, prefix=""):
    for path, ln, text in parse_added(diff_text):
        for cat in scan_line(text, path, ctx):
            report.add(path, cat, ln, prefix)


def check_current_identity(ctx, report):
    for which in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        r = subprocess.run(["git", "var", which], cwd=ctx.root, capture_output=True, text=True)
        m = re.match(r"^(.*) <(.*)> \d+ [+-]\d{4}$", r.stdout.strip())
        if not m:
            report.add("git config", "git identity is not configured (set user.name/user.email locally)")
        elif identity_problem(m.group(1), m.group(2), ctx):
            report.add("git config", identity_problem(m.group(1), m.group(2), ctx))


# ---------------------------------------------------------------------------------------------- modes

def run_staged(ctx):
    report = Report()
    names = [n for n in git(["diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=ACMR"],
                            cwd=ctx.root).decode("utf-8", "replace").split("\0") if n]
    for n in names:
        for cat in path_problems(n, ctx):
            report.add(n, cat)
    diff = git(["diff", "--cached", "-U0", "--no-color", "--no-renames", "--diff-filter=ACMR"], cwd=ctx.root)
    check_added(diff.decode("utf-8", errors="replace"), ctx, report)
    check_current_identity(ctx, report)
    return report, f"staged: {len(names)} file(s) checked"


def run_audit(ctx):
    report = Report()
    entries = git(["ls-files", "-s", "-z"], cwd=ctx.root).decode("utf-8", "replace").split("\0")
    reader = BatchReader(ctx.root)
    count = 0
    try:
        for e in entries:
            m = re.match(r"^(\d+) ([0-9a-f]+) \d\t(.*)$", e, re.S)
            if not m or m.group(1) == "160000":
                continue
            sha, path = m.group(2), m.group(3)
            count += 1
            for cat in path_problems(path, ctx):
                report.add(path, cat)
            data = reader.blob(sha)
            scan_blob(data, path, ctx, report)
            work = ctx.root / path
            try:  # the working copy can differ from the index (edited after staging)
                if work.is_file() and not work.is_symlink() and work.stat().st_size <= MAX_TEXT:
                    wdata = work.read_bytes()
                    if wdata != data:
                        scan_blob(wdata, path, ctx, report)
            except OSError:
                pass
    finally:
        reader.close()
    check_current_identity(ctx, report)
    return report, f"audit: {count} tracked/staged file(s) checked"


def split_ident(s):
    m = re.match(r"^(.*?)\s*<([^>]*)>", s)
    return (m.group(1), m.group(2)) if m else (s, "")


def check_commit(sha, ctx, report):
    short = sha[:7] + " "
    raw = git(["show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", sha], cwd=ctx.root).decode("utf-8", "replace")
    an, ae, cn, ce, msg = (raw.split("\0", 4) + [""] * 5)[:5]
    for label, n, e in (("author", an, ae), ("committer", cn, ce)):
        p = identity_problem(n, e, ctx)
        if p:
            report.add(f"commit {label}", p, prefix=short)
    for ln, cat in scan_text(msg, "commit message", ctx):
        report.add("commit message", cat, ln, short)
    names = git(["diff-tree", "-r", "--root", "-m", "--no-commit-id", "--name-only", "-z", "--no-renames", sha],
                cwd=ctx.root).decode("utf-8", "replace").split("\0")
    for n in dict.fromkeys(n for n in names if n):
        for cat in path_problems(n, ctx):
            report.add(n, cat, prefix=short)
    diff = git(["diff-tree", "-r", "-p", "-U0", "--root", "-m", "--no-commit-id", "--no-renames", sha], cwd=ctx.root)
    check_added(diff.decode("utf-8", errors="replace"), ctx, report, short)


def commits_for(local, remote, root):
    if remote != ZERO:
        r = subprocess.run(["git", "rev-list", local, "--not", remote], cwd=root, capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout.split()
    return git(["rev-list", local, "--not", "--remotes"], cwd=root).decode().split()


def redact_url(url):
    return re.sub(r"(://)[^/@\s]*@", r"\1<credentials-removed>@", url)


def run_pre_push(ctx, argv_remote):
    report = Report()
    name = argv_remote[0] if argv_remote else "?"
    url = argv_remote[1] if len(argv_remote) > 1 else "?"
    if re.match(r"(?i)http://", url):
        report.add("remote URL", "plain http:// remote refused (use https or ssh)")
    refs = []
    for line in sys.stdin.read().splitlines():
        parts = line.split()
        if len(parts) == 4:
            refs.append(parts)
    checked_commits, seen_commits, seen_blobs = 0, set(), set()
    reader = BatchReader(ctx.root)
    files = 0
    try:
        for _lref, lsha, _rref, rsha in refs:
            if lsha == ZERO:
                continue  # deleting a remote ref sends nothing
            for c in commits_for(lsha, rsha, ctx.root):
                if c not in seen_commits:
                    seen_commits.add(c)
                    check_commit(c, ctx, report)
            if git(["cat-file", "-t", lsha], cwd=ctx.root).strip() == b"tag":
                body = git(["cat-file", "tag", lsha], cwd=ctx.root).decode("utf-8", "replace")
                head, _, msg = body.partition("\n\n")
                for hl in head.splitlines():
                    if hl.startswith("tagger "):
                        n, e = split_ident(hl[7:])
                        p = identity_problem(n, e, ctx)
                        if p:
                            report.add("tag tagger", p, prefix=lsha[:7] + " ")
                for ln, cat in scan_text(msg, "tag message", ctx):
                    report.add("tag message", cat, ln, lsha[:7] + " ")
            tree = git(["ls-tree", "-r", "-z", "--long", lsha], cwd=ctx.root).decode("utf-8", "replace")
            for ent in tree.split("\0"):
                m = re.match(r"^(\d+) (\w+) ([0-9a-f]+)\s+\S+\t(.*)$", ent, re.S)
                if not m or m.group(2) != "blob":
                    continue
                sha, path = m.group(3), m.group(4)
                if (sha, path) in seen_blobs:
                    continue
                seen_blobs.add((sha, path))
                files += 1
                for cat in path_problems(path, ctx):
                    report.add(path, cat)
                scan_blob(reader.blob(sha), path, ctx, report)
    finally:
        reader.close()
    checked_commits = len(seen_commits)
    banner = (f"pre-push: remote '{redact_url(name)}' -> {redact_url(url)}; "
              f"{checked_commits} commit(s) and {files} file(s) at the pushed tip(s) checked")
    return report, banner


FIX_TEXT = {
    "staged": "Fix: remove it, or add the file to .gitignore. Do not use --no-verify.",
    "pre-push": ("Nothing was pushed. History is permanent once published and is not rewritten for you. Fix locally: "
                 "scrub the files, then `git commit --amend` (last commit), `git rebase -i` (older ones), or squash "
                 "everything into one clean commit (`git reset --soft <first commit>`; commit again), and set "
                 "`git config user.name job-applier` / `git config user.email noreply@job-applier.invalid`. "
                 "Reviewed terms can be allowed in .git/pii-allow.txt. Then push again."),
    "audit": "Scrub these before the first commit. Allow reviewed terms in .git/pii-allow.txt.",
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    modes = [m for m in ("--staged", "--pre-push", "--audit") if m in argv]
    if len(modes) != 1:
        print("usage: pii_check.py --staged | --pre-push [remote-name url] | --audit", file=sys.stderr)
        return 1
    mode = modes[0][2:]
    rest = [a for a in argv if a != modes[0]]
    if os.environ.get("PII_CHECK_TEST_CRASH") == "1":
        raise RuntimeError("simulated crash")
    root = Path(git(["rev-parse", "--show-toplevel"]).decode().strip())
    ctx = Ctx(root)
    if mode == "staged":
        report, banner = run_staged(ctx)
    elif mode == "audit":
        report, banner = run_audit(ctx)
    else:
        report, banner = run_pre_push(ctx, rest)
    if mode != "staged" or report:
        print(banner, file=sys.stderr)
    if report:
        lines = report.render(ctx)
        head = {"staged": "Commit blocked", "pre-push": "Push blocked", "audit": "Audit found problems"}[mode]
        print(f"{head}: personal data or secrets found (values are not shown).", file=sys.stderr)
        for line in lines[:MAX_REPORT]:
            print("  - " + line, file=sys.stderr)
        if len(lines) > MAX_REPORT:
            print(f"  ... and {len(lines) - MAX_REPORT} more", file=sys.stderr)
        print(FIX_TEXT[mode], file=sys.stderr)
        return 1
    return 0


def safe_main():
    try:
        return main()
    except BaseException as exc:  # fail closed: a broken check must never wave a push through
        if isinstance(exc, SystemExit) and exc.code == 0:
            return 0
        print(f"pii_check failed ({type(exc).__name__}); blocking to be safe. Fix the checker, do not bypass it.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(safe_main())
