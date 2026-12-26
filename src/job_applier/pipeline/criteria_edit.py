"""Small, careful edits to the weak title list in config/criteria.toml.

The file is edited as text: the word is inserted into (or taken out of) the existing ``title_weak = [...]`` array, so
comments and layout stay as they are. The result is parsed before it replaces the file, the old file is kept as
``criteria.toml.bak``, and the swap is atomic (write a temp file next to it, then ``os.replace``)."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path

KEY = "title_weak"
_WORD = re.compile(r"[A-Za-z][A-Za-z -]*")


def clean_word(word: object) -> tuple[str, str]:
    """(word, "") when it is a short plain phrase (letters, spaces and hyphens, at most 30 characters), else ("", why)."""
    if not isinstance(word, str):
        return "", "That is not a word I can add."
    w = " ".join(word.split()).lower()
    if not w:
        return "", "There is no word to add."
    if len(w) > 30:
        return "", "That is too long. Use a short word or phrase."
    if not _WORD.fullmatch(w):
        return "", "Use only letters, spaces and hyphens."
    return w, ""


def _array_span(text: str) -> tuple[int, int]:
    """(index after '[', index of the matching ']') for the title_weak array, skipping strings and comments."""
    m = re.search(rf"^[ \t]*{KEY}[ \t]*=[ \t]*\[", text, re.M)
    if not m:
        raise ValueError(f"{KEY} is not in the rules file")
    i, depth, start = m.end(), 1, m.end()
    while i < len(text):
        c = text[i]
        if c == "#":
            i = text.find("\n", i)
            if i < 0:
                break
        elif c in "\"'":
            j = i + 1
            while j < len(text) and text[j] != c:
                j += 2 if (c == '"' and text[j] == "\\") else 1
            i = j
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return start, i
        i += 1
    raise ValueError(f"{KEY} is not closed in the rules file")


def _values(text: str) -> list[str]:
    return [str(x) for x in tomllib.loads(text).get(KEY, [])]


def _insert(text: str, word: str) -> str:
    start, end = _array_span(text)
    body = text[start:end]
    line_start = text.rfind("\n", start, end) + 1  # start of the line holding the closing bracket
    if body.strip() and text[line_start:end].strip() == "":  # closing bracket on its own line
        # add the missing comma after the last real value (a trailing comment stays where it is)
        fixed = _comma_after_last_value(text[start:line_start])
        indent = re.match(r"[ \t]*", next((ln for ln in body.split("\n") if ln.strip() and not ln.strip().startswith("#")), "  ")).group(0) or "  "
        return text[:start] + fixed + f'{indent}"{word}",\n' + text[line_start:]
    body = body.rstrip()
    if body and not body.endswith(","):
        body += ","
    return text[:start] + body + (" " if body else "") + f'"{word}"' + text[end:]


def _comma_after_last_value(chunk: str) -> str:
    """Make sure the last value in the array text has a comma after it. Comments are left alone."""
    lines = chunk.split("\n")
    for k in range(len(lines) - 1, -1, -1):
        ln = lines[k]
        code, hash_, comment = _split_comment(ln)
        if not code.strip():
            continue
        if not code.rstrip().endswith(","):
            lines[k] = code.rstrip() + "," + (("  " + hash_ + comment) if hash_ else "")
        break
    return "\n".join(lines)


def _split_comment(line: str) -> tuple[str, str, str]:
    q = ""
    for i, c in enumerate(line):
        if q:
            if c == q:
                q = ""
        elif c in "\"'":
            q = c
        elif c == "#":
            return line[:i], "#", line[i + 1:]
    return line, "", ""


def _remove(text: str, word: str) -> str:
    start, end = _array_span(text)
    body = text[start:end]
    pat = re.compile(rf'[ \t]*"{re.escape(word)}"[ \t]*,?[ \t]*(?:\n)?', re.I)
    ms = list(pat.finditer(body))
    if not ms:
        raise ValueError("not in the list")
    m = ms[-1]
    new = body[:m.start()] + body[m.end():]
    if "\n" not in text[start + m.start():start + m.end()] and new.rstrip().endswith(","):
        new = new.rstrip().rstrip(",") + (body[len(body.rstrip()):] if not body.endswith("\n") else "")
    return text[:start] + new + text[end:]


def _write(path: Path, text: str, want: str, present: bool) -> None:
    got = _values(text)  # raises when the result is not valid TOML
    if (want.lower() in (g.lower() for g in got)) != present:
        raise ValueError("the edit did not give the expected list")
    path = Path(path)
    shutil.copy2(path, path.with_name(path.name + ".bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def add_weak_word(path: Path | str, word: object) -> tuple[bool, str, str]:
    """Add ``word`` to title_weak. Returns (ok, message, cleaned word). Already there is ok (nothing is written)."""
    w, why = clean_word(word)
    if why:
        return False, why, ""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        if w in (v.lower() for v in _values(text)):
            return True, "That word is already allowed through.", w
        _write(path, _insert(text, w), w, True)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return False, "Could not change the rules file. Nothing was changed.", w
    return True, "Added.", w


def remove_weak_word(path: Path | str, word: object) -> tuple[bool, str, str]:
    w, why = clean_word(word)
    if why:
        return False, why, ""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        if w not in (v.lower() for v in _values(text)):
            return True, "That word is not in the list.", w
        _write(path, _remove(text, w), w, False)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return False, "Could not change the rules file. Nothing was changed.", w
    return True, "Taken out again.", w
