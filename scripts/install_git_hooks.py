#!/usr/bin/env python3
"""Install the pre-commit and pre-push hooks that keep personal data and secrets out of git.

    python3 scripts/install_git_hooks.py

Both hooks written to .git/hooks/ are thin wrappers that run scripts/pii_check.py (the shared checker; see
its docstring for every rule). git does not track .git/hooks, so nothing about them is committed. They read
YOUR real values from config/profile.toml and .env on this machine and report only the category and the file,
never the value. `git commit --no-verify` / `git push --no-verify` skip hooks and cannot be prevented: do not.
If the checker is missing or crashes, the hook fails closed (blocks).
"""

from __future__ import annotations

import shlex
import stat
import subprocess
import sys
from pathlib import Path

CHECKER = Path(__file__).resolve().with_name("pii_check.py")


def wrapper(mode: str) -> str:
    return (f"#!/bin/sh\n# job-applier {mode} hook: installed by scripts/install_git_hooks.py\n"
            f"exec python3 {shlex.quote(str(CHECKER))} --{mode} \"$@\"\n")


def main() -> int:
    root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
    hooks = Path(subprocess.check_output(["git", "rev-parse", "--git-path", "hooks"], cwd=root, text=True).strip())
    hooks = hooks if hooks.is_absolute() else root / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    for name, mode in (("pre-commit", "staged"), ("pre-push", "pre-push")):
        hook = hooks / name
        hook.write_text(wrapper(mode))
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"installed {hook}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
