"""SQLite cache of validated LLM outputs.

Why: re-running the pipeline over unchanged jobs must not spend requests (free
tiers are tiny). Keys are SHA-256 hashes, so no prompt text is stored in the key.
The *value* is the model's validated output (it is derived from job text and the
resume, so the file lives under data/, which is git-ignored). Only outputs that
passed validation are stored; ``LLMClient`` enforces that.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

log = logging.getLogger(__name__)


class LLMCache:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # closing() closes the handle; sqlite's own "with" only commits.
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS llm_cache ("
                "key TEXT PRIMARY KEY, task TEXT NOT NULL, model TEXT NOT NULL, "
                "text TEXT NOT NULL, created_at REAL NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        # A fresh short-lived connection per operation keeps this thread-safe and
        # avoids holding file locks.
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def make_key(*parts: str) -> str:
        # JSON list encoding makes the boundaries unambiguous ("ab","c" != "a","bc").
        return hashlib.sha256(json.dumps(list(parts)).encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT text FROM llm_cache WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def put(self, key: str, text: str, *, task: str, model: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO llm_cache (key, task, model, text, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, task, model, text, time.time()),
                )
        finally:
            conn.close()

    def clear(self, task: str | None = None) -> int:
        """Delete all entries (or only one task's). Returns the number removed."""
        conn = self._connect()
        try:
            with conn:
                if task is None:
                    cur = conn.execute("DELETE FROM llm_cache")
                else:
                    cur = conn.execute("DELETE FROM llm_cache WHERE task = ?", (task,))
                return cur.rowcount
        finally:
            conn.close()
