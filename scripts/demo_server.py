#!/usr/bin/env python3
"""Run the web app in-process on a spare port against a DEMO root (or a COPY of a real jobs.db).

    python3 scripts/demo_server.py --root DIR [--port 8799]                 # fake demo data (reused if DIR has it)
    python3 scripts/demo_server.py --root DIR --db PATH [--config DIR]      # copy of a real jobs.db, read-write

Never uses port 8765 and never opens the original database: --db is COPIED into DIR/data/jobs.db first.
--config copies only criteria.toml, settings.toml, profile.toml, answer_bank.csv and resume_template.tex
(add --config-local to also copy settings.local.toml; .env files are never copied).
Prints the URL and the sign-in cookie token, then runs until killed.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

from job_applier.config import PaceSettings, Settings, load_criteria  # noqa: E402
from job_applier.models import Criteria  # noqa: E402
from job_applier.web import server  # noqa: E402

CONFIG_FILES = ("criteria.toml", "settings.toml", "profile.toml", "answer_bank.csv", "resume_template.tex")


class _IdleWorker:
    def can_interact(self, job_id):
        return False

    def has_parked(self, job_id):
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, help="demo project root (built if empty)")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--db", default="", help="copy this jobs.db into the demo root instead of fake data")
    ap.add_argument("--config", default="", help="with --db: copy the config files from this directory")
    ap.add_argument("--config-local", action="store_true", help="also copy settings.local.toml (private overrides)")
    args = ap.parse_args()
    if args.port == 8765:
        ap.error("port 8765 is the real app's port; pick another")
    root = Path(args.root).resolve()
    db_path = root / "data" / "jobs.db"
    if args.db:
        src = Path(args.db).resolve()
        if not src.is_file():
            ap.error(f"no such database: {src}")
        if src == db_path:
            ap.error("--db must not point inside the demo root")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        import sqlite3
        a = sqlite3.connect(f"file:{src}?mode=ro", uri=True)  # a consistent snapshot, even while the app is writing
        b = sqlite3.connect(str(db_path))
        a.backup(b)
        a.close()
        b.close()
        cfg = root / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        names = CONFIG_FILES + (("settings.local.toml",) if args.config_local else ())
        if args.config:
            for n in names:
                if (Path(args.config) / n).is_file():
                    shutil.copyfile(Path(args.config) / n, cfg / n)
        from job_applier.config import load_settings
        settings = load_settings(root) if (cfg / "settings.toml").is_file() else Settings(root=root)
        settings.pace = PaceSettings(mode="selected")
        try:
            crit = load_criteria(settings)
        except Exception:  # noqa: BLE001 - no criteria copied: the pages still open
            crit = Criteria()
    else:
        from make_demo_screenshots import build_demo_root
        if db_path.is_file():
            settings = Settings(root=root, pace=PaceSettings(mode="selected"))
            settings.web.greeting_name = "Alex"
            crit = Criteria(title_include=["software", "developer", "engineer", "data"], max_required_years=3)
        else:
            settings, crit, _ids = build_demo_root(root)
    app = server.App(settings, settings.data_dir, worker=_IdleWorker(), criteria_loader=lambda s: crit)
    _dev, token = app.devices.add("Demo browser")
    srv = server.make_server(app, "127.0.0.1", args.port)
    server.serve_in_thread(srv)
    print(f"demo server: http://127.0.0.1:{args.port}/", flush=True)
    print(f"cookie: ja_session={token}", flush=True)
    print(f"root: {root}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
