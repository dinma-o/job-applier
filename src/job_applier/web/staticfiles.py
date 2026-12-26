"""The static files (CSS, JS, icons) read into memory once, when the app starts.

The HTML comes from code loaded at start, so the files it points at must come from the same moment: editing a file
on disk changes nothing until the app is started again. Each file has a short content hash that the page adds to its
URL (``?v=1a2b3c4d``), so a browser never keeps an old copy after a restart."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"
TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".webmanifest": "application/manifest+json", ".png": "image/png"}
NAME = re.compile(r"[A-Za-z0-9_.-]+\.(css|js|webmanifest|png)")


class Snapshot:
    def __init__(self, directory: Path = STATIC_DIR):
        self.files: dict[str, tuple[bytes, str]] = {}
        self.versions: dict[str, str] = {}
        for f in sorted(Path(directory).iterdir()):
            if f.is_file() and NAME.fullmatch(f.name) and f.suffix in TYPES:
                data = f.read_bytes()
                self.files[f.name] = (data, TYPES[f.suffix])
                self.versions[f.name] = hashlib.sha256(data).hexdigest()[:8]

    def get(self, name: str):
        return self.files.get(name) if NAME.fullmatch(name or "") and ".." not in name else None

    def url(self, name: str) -> str:
        v = self.versions.get(name)
        return f"/static/{name}" + (f"?v={v}" if v else "")


CURRENT = Snapshot()  # replaced by each App at start, so the pages and the files always come from the same moment


def url(name: str) -> str:
    return CURRENT.url(name)
