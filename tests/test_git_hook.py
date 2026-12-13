"""The pre-commit hook must block personal data and secrets, and must not block ordinary code.

Everything here uses a throwaway git repository and made-up personal details."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "scripts" / "install_git_hooks.py"

PROFILE = '''name = "Jane Testperson"
email = "jane.testperson@example.org"
phone = "+1 555-123-4567"
location = "Springfield, ZZ, Nowhere"

[links]
github = "https://github.com/janetestperson"

[[experiences]]
title = "Developer"
location = "Remote"
'''


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "job-applier")
        self.git("config", "user.email", "noreply@job-applier.invalid")
        (self.repo / "config").mkdir()
        (self.repo / "config" / "profile.toml").write_text(PROFILE)
        (self.repo / ".env").write_text("SOME_KEY=zzTopSecretValue12345\n")
        subprocess.run([sys.executable, str(INSTALLER)], cwd=self.repo, check=True, capture_output=True)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True)

    def stage(self, name: str, text: str = "x = 1\n", force: bool = False):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", *(["-f"] if force else []), name)

    def hook(self):
        return subprocess.run([str(self.repo / ".git" / "hooks" / "pre-commit")], cwd=self.repo,
                              capture_output=True, text=True)

    def test_ordinary_code_passes_and_job_entry_cities_are_not_personal(self):
        self.stage("src/app.py", "CITY = 'Remote'\nprint('hello')\n")
        self.assertEqual(self.hook().returncode, 0, self.hook().stderr)

    def test_own_email_phone_name_handle_and_city_are_blocked_without_echoing_them(self):
        for text in ("contact jane.testperson@example.org", "call 555-123-4567", "by Testperson",
                     "see github.com/janetestperson", "lives in Springfield, ZZ, Nowhere"):
            with self.subTest(text=text):
                self.git("reset", "-q")
                self.stage("docs/notes.md", text + "\n")
                result = self.hook()
                self.assertEqual(result.returncode, 1)
                self.assertIn("docs/notes.md", result.stderr)
                for secret in ("jane.testperson", "555-123", "Testperson", "janetestperson", "Springfield"):
                    self.assertNotIn(secret, result.stderr)  # the report names the file, never the value

    def test_secret_files_and_personal_folders_are_blocked_even_if_forced_in(self):
        for name in (".env", "config/profile.toml", "config/answer_bank.csv", "resume/me.pdf",
                     "data/jobs.db", "data/browser-profile/Default/Cookies", "notes/key.pem"):
            with self.subTest(name=name):
                self.git("reset", "-q")
                self.stage(name, "placeholder\n", force=True)
                self.assertEqual(self.hook().returncode, 1, name)

    def test_a_value_copied_from_the_env_file_is_blocked(self):
        self.stage("src/oops.py", "KEY = 'zzTopSecretValue12345'\n")
        result = self.hook()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("zzTopSecretValue12345", result.stderr)

    def test_real_key_shapes_are_blocked(self):
        self.stage("src/k.py", "k = 'AIza" + "A" * 35 + "'\n")
        self.assertEqual(self.hook().returncode, 1)

    def test_binary_files_do_not_crash_the_hook(self):
        path = self.repo / "src" / "blob.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(range(256)) * 4)
        self.git("add", "src/blob.bin")
        self.assertEqual(self.hook().returncode, 0)


CHECKER = ROOT / "scripts" / "pii_check.py"
REAL_EMAIL = "jane" + "@" + "gmail.com"          # built at runtime so this file holds no real-looking shapes
REAL_PHONE = "613-" + "837-" + "4821"
HOME_PATH = "/Us" + "ers/jdoe/project"
CRED_URL = "https://bob:" + "hunter2pass@host.invalid/x"
FAKE_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


class PushTests(unittest.TestCase):
    def setUp(self):
        import os
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "work"
        self.remote = Path(self.tmp.name) / "remote.git"
        self.repo.mkdir()
        self.env = {**os.environ, **FAKE_ENV}
        self.run_git(self.tmp.name, "init", "-q", "--bare", str(self.remote))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "job-applier")
        self.git("config", "user.email", "noreply@job-applier.invalid")
        self.git("remote", "add", "origin", str(self.remote))
        (self.repo / "config").mkdir()
        (self.repo / "config" / "profile.toml").write_text(PROFILE + 'org = "Globex Fictional Systems"\n')
        subprocess.run([sys.executable, str(INSTALLER)], cwd=self.repo, check=True, capture_output=True, env=self.env)

    def run_git(self, cwd, *args, **kw):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=kw.get("env", self.env))

    def git(self, *args, **kw):
        return self.run_git(self.repo, *args, **kw)

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)

    def commit(self, name, text, msg="add file", env=None, hooks=False):
        self.write(name, text)
        self.git("add", "-f", name)
        args = [] if hooks else ["--no-verify"]  # build history without the pre-commit hook; pre-push must catch it
        r = self.git("commit", "-q", *args, "-m", msg, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def push(self):
        return self.git("push", "origin", "main")

    def assertBlocked(self, result, *secrets):
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("Push blocked", result.stderr)
        for secret in secrets + ("jane.testperson", "Globex", "hunter2pass", "837-4821", "jdoe"):
            self.assertNotIn(secret, result.stderr)
        return result.stderr

    def test_clean_history_pushes(self):
        self.commit("src/a.py", "print('hi')\n")
        self.commit("src/b.py", "x = 'noreply@job-applier.invalid'\nphone = '416-555-0199'\n")
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pre-push: remote", r.stderr)
        self.assertEqual(self.run_git(self.remote, "rev-list", "--all", "--count").stdout.strip(), "2")

    def test_own_email_in_commit_message_blocked(self):
        self.commit("src/a.py", "x = 1\n", msg="mail jane.testperson@example.org")
        err = self.assertBlocked(self.push())
        self.assertIn("commit message", err)

    def test_author_with_real_looking_email_blocked(self):
        import os
        env = {**self.env, "GIT_AUTHOR_NAME": "Someone", "GIT_AUTHOR_EMAIL": REAL_EMAIL}
        self.commit("src/a.py", "x = 1\n", env=env)
        err = self.assertBlocked(self.push(), REAL_EMAIL, "Someone")
        self.assertIn("author", err)

    def test_pii_in_earlier_commit_removed_later_is_still_blocked(self):
        self.commit("src/a.py", "email = '" + REAL_EMAIL + "'\n")
        self.commit("src/a.py", "email = None\n", msg="remove it")
        err = self.assertBlocked(self.push(), REAL_EMAIL)
        self.assertIn("src/a.py:1: email address", err)

    def test_forced_blocked_file_in_history_blocked_even_if_deleted(self):
        self.commit("resume/me.txt", "hello\n")
        self.git("rm", "-q", "-r", "resume")
        self.git("commit", "-q", "--no-verify", "-m", "drop")
        self.assertBlocked(self.push())

    def test_docs_folder_is_blocked_everywhere(self):
        self.commit("docs/notes.md", "design ideas\n")
        self.assertBlocked(self.push())
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.write("docs/x.md", "y\n")
        self.git("add", "-f", "docs/x.md")
        r = subprocess.run([str(self.repo / ".git" / "hooks" / "pre-commit")], cwd=self.repo, capture_output=True,
                           text=True, env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("personal working documents", r.stderr)
        a = subprocess.run([sys.executable, str(CHECKER), "--audit"], cwd=self.repo, capture_output=True, text=True, env=self.env)
        self.assertEqual(a.returncode, 1)
        self.assertIn("docs/x.md: personal working documents", a.stderr)

    def test_home_path_in_tip_tree_blocked(self):
        self.commit("src/a.py", "P = '" + HOME_PATH + "'\n")
        err = self.assertBlocked(self.push())
        self.assertIn("src/a.py:1: absolute home-directory path", err)

    def test_phone_blocked_but_555_allowed(self):
        self.commit("notes.txt", "call 416-555-0123\n")
        self.assertEqual(self.push().returncode, 0)
        self.commit("notes.txt", "call " + REAL_PHONE + "\n", msg="n2")
        err = self.assertBlocked(self.push(), REAL_PHONE)
        self.assertIn("notes.txt:1: phone number", err)

    def test_employer_blocked_then_allowed_via_allow_file(self):
        self.commit("src/a.py", "# worked at Globex Fictional Systems\n")
        err = self.assertBlocked(self.push())
        self.assertIn("your employer or school", err)
        (self.repo / ".git" / "pii-allow.txt").write_text("# reviewed\nGlobex Fictional Systems\nglobex\n")
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_credential_in_url_blocked(self):
        self.commit("src/a.py", "U = '" + CRED_URL + "'\n")
        err = self.assertBlocked(self.push())
        self.assertIn("URL with embedded credentials", err)

    def test_binary_pdf_blocked(self):
        self.commit("docs_out/cv.pdf", b"%PDF-1.4\x00\x01\x02binary")
        err = self.assertBlocked(self.push())
        self.assertIn("binary or key file", err)

    def test_plain_http_remote_refused(self):
        self.commit("src/a.py", "x = 1\n")
        hook = self.repo / ".git" / "hooks" / "pre-push"
        r = subprocess.run([str(hook), "origin", "http://host.invalid/r.git"], cwd=self.repo, capture_output=True,
                           text=True, env=self.env, input="refs/heads/main %s refs/heads/main %s\n" % (
                               self.git("rev-parse", "HEAD").stdout.strip(), "0" * 40))
        self.assertEqual(r.returncode, 1)
        self.assertIn("plain http://", r.stderr)

    def test_crash_fails_closed(self):
        import os
        r = subprocess.run([sys.executable, str(CHECKER), "--audit"], cwd=self.repo, capture_output=True, text=True,
                           env={**self.env, "PII_CHECK_TEST_CRASH": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("blocking to be safe", r.stderr)
        r = subprocess.run([sys.executable, str(CHECKER), "--audit"], cwd=self.tmp.name, capture_output=True, text=True,
                           env=self.env)  # not a git repo
        self.assertEqual(r.returncode, 1)

    def test_corrupt_profile_still_runs_checks(self):
        (self.repo / "config" / "profile.toml").write_bytes(b"\xff\xfe[[[ = = \x00 garbage\n")
        self.commit("src/a.py", "e = '" + REAL_EMAIL + "'\n")
        self.assertBlocked(self.push(), REAL_EMAIL)

    def test_pre_commit_still_blocks_and_checks_identity(self):
        self.write("src/a.py", "e = '" + REAL_EMAIL + "'\n")
        self.git("add", "src/a.py")
        r = self.git("commit", "-q", "-m", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(REAL_EMAIL, r.stderr)
        self.git("reset", "-q")
        self.git("config", "user.email", REAL_EMAIL)
        self.write("src/b.py", "x = 1\n")
        self.git("add", "src/b.py")
        r = self.git("commit", "-q", "-m", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("git identity", r.stderr)
        self.assertNotIn(REAL_EMAIL, r.stderr)

    def test_audit_reports_category_and_line_only(self):
        self.write("src/a.py", "ok = 1\ne = '" + REAL_EMAIL + "'\n")
        self.write("src/b.py", "fine = 2\n")
        self.git("add", "src")
        r = subprocess.run([sys.executable, str(CHECKER), "--audit"], cwd=self.repo, capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("src/a.py:2: email address", r.stderr)
        self.assertNotIn("src/b.py", r.stderr)
        self.assertNotIn(REAL_EMAIL, r.stderr)
        self.git("rm", "-q", "-f", "--cached", "src/a.py")
        r = subprocess.run([sys.executable, str(CHECKER), "--audit"], cwd=self.repo, capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
