"""CSV read/write helpers (stdlib csv).

Reading tolerates a UTF-8 BOM (Excel's "CSV UTF-8" export). Writing escapes every
string with ``escape_cell`` (formula injection) and is atomic, so a crash never
leaves a half-written file.
"""

from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path
from typing import Any

from .safety import escape_cell

# Cells in real sheets can be long (notes); the default 128 KB field cap is plenty
# but make it explicit so a hostile file cannot make us buffer unbounded fields.
csv.field_size_limit(1_000_000)


def read_csv_dicts(path: str | Path) -> list[dict[str, str]]:
    """Rows as dicts keyed by stripped header. Missing cells become ""."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        try:
            header = [h.strip() for h in next(reader)]
        except StopIteration:
            return []
        rows: list[dict[str, str]] = []
        for raw in reader:
            row = {h: (raw[i] if i < len(raw) else "") for i, h in enumerate(header) if h}
            rows.append(row)
        return rows


def write_csv(path: str | Path, header: list[str], rows: list[list[Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow([escape_cell(h) for h in header])
            for row in rows:
                writer.writerow([escape_cell(v) if v is not None else "" for v in row])
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
