"""Minimal .xlsx reader/writer built on zipfile + ElementTree (stdlib only).

Why not openpyxl: the project may not install packages. Why the reader is more
than "read strings": the user's real sheet stores each company's careers link as
a hyperlink EMBEDDED on the cell (the cell text is just the company name), so
the reader returns ``Cell(value, hyperlink)`` and resolves hyperlinks from the
sheet's relationship file, from ``location`` attributes, and from
``=HYPERLINK("url","text")`` formulas.

The writer produces plain OOXML (inline strings, one bold header style, frozen
header row, autofilter) that Excel, Numbers and Google Sheets open. Every string
passes through ``escape_cell`` so job titles from the internet cannot become
formulas.

Untrusted-file hardening: total uncompressed size is capped (zip bomb), and
files that declare a DTD/entities are refused (entity-expansion attacks).
"""

from __future__ import annotations

import datetime as dt
import math
import os
import posixpath
import re
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Union
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from .safety import escape_cell

MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_CELL_CHARS = 32767  # Excel's per-cell limit
MAX_HYPERLINK_CELLS = 10_000  # per <hyperlink ref=...> range, guards absurd refs

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
REL_HYPERLINK = NS_REL + "/hyperlink"
REL_WORKSHEET = NS_REL + "/worksheet"
REL_STYLES = NS_REL + "/styles"


class XlsxError(ValueError):
    """The file is not a readable (or not a safe) .xlsx."""


@dataclass
class Cell:
    value: str
    hyperlink: str = ""


@dataclass
class Link:
    """A hyperlinked cell for ``write_xlsx``: visible ``text`` that opens ``url``."""

    text: str
    url: str


CellInput = Union[str, int, float, bool, None, Link]


# =============================================================================
# Reading
# =============================================================================


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attr(el: ET.Element, name: str) -> str | None:
    """Attribute by local name, ignoring namespace (r:id vs strict-OOXML variants)."""
    for key, val in el.attrib.items():
        if _local(key) == name:
            return val
    return None


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _child(el: ET.Element, name: str) -> ET.Element | None:
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def read_xlsx(path: str | Path) -> dict[str, list[list[Cell]]]:
    """Return ``{sheet name: rows}`` in workbook order; each row is a list of Cells.

    Rows keep their sheet position (an empty sheet row becomes ``[]``) so a
    hyperlink ``ref="A2"`` lines up with ``rows[1][0]``. Cells missing inside a
    row are padded with ``Cell("")``.
    """
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise XlsxError(f"not a valid .xlsx (zip) file: {path}") from e
    with zf:
        total = sum(i.file_size for i in zf.infolist())
        if total > MAX_UNCOMPRESSED_BYTES:
            raise XlsxError(
                f"refusing {path}: uncompressed size {total} exceeds {MAX_UNCOMPRESSED_BYTES} bytes"
            )
        names = set(zf.namelist())
        workbook = _parse_xml(zf, "xl/workbook.xml")
        wb_rels = _read_rels(zf, "xl/_rels/workbook.xml.rels", base="xl")
        shared = _read_shared_strings(zf, names, wb_rels)
        date_styles = _read_date_styles(zf, names, wb_rels)

        sheets: dict[str, list[list[Cell]]] = {}
        sheets_el = _child(workbook, "sheets")
        for sheet_el in _children(sheets_el, "sheet") if sheets_el is not None else []:
            name = sheet_el.get("name") or f"Sheet{len(sheets) + 1}"
            rid = _attr(sheet_el, "id")
            target = wb_rels.get(rid or "", ("", False))[0]
            if not target or target not in names:
                continue  # chartsheet or dangling reference
            if name in sheets:  # Excel forbids duplicates; stay safe on odd files
                name = f"{name} ({len(sheets) + 1})"
            sheets[name] = _read_sheet(zf, target, shared, date_styles)
        return sheets


def _parse_xml(zf: zipfile.ZipFile, member: str) -> ET.Element:
    try:
        data = zf.read(member)
    except KeyError as e:
        raise XlsxError(f"missing {member}") from e
    if b"<!DOCTYPE" in data[:4096].upper() or b"<!ENTITY" in data.upper():
        raise XlsxError(f"refusing {member}: DTD/entity declarations are not allowed")
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise XlsxError(f"{member} is not valid XML: {e}") from e


def _read_rels(zf: zipfile.ZipFile, member: str, *, base: str) -> dict[str, tuple[str, bool]]:
    """Map relationship Id -> (resolved target, is_external)."""
    try:
        root = _parse_xml(zf, member)
    except XlsxError:
        return {}
    out: dict[str, tuple[str, bool]] = {}
    for rel in root:
        rid, target = rel.get("Id"), rel.get("Target")
        if not rid or target is None:
            continue
        external = (rel.get("TargetMode") or "").lower() == "external"
        if not external:
            target = target.lstrip("/") if target.startswith("/") else posixpath.normpath(
                posixpath.join(base, target)
            )
        out[rid] = (target, external)
    return out


def _si_text(si: ET.Element) -> str:
    """Text of a shared-string item or inline string, incl. rich-text runs."""
    parts: list[str] = []
    for child in si:
        tag = _local(child.tag)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":  # rich-text run; phonetic runs (rPh) are skipped on purpose
            for t in _children(child, "t"):
                parts.append(t.text or "")
    return "".join(parts)


def _read_shared_strings(zf: zipfile.ZipFile, names: set[str], rels: dict) -> list[str]:
    target = "xl/sharedStrings.xml"
    for t, _ext in rels.values():
        if t.endswith("sharedStrings.xml"):
            target = t
    if target not in names:
        return []
    root = _parse_xml(zf, target)
    return [_si_text(si) for si in _children(root, "si")]


_BUILTIN_DATE_FMTS = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))
_FMT_QUOTED = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')


def _is_date_format(code: str) -> bool:
    code = _FMT_QUOTED.sub("", code.lower())
    return bool(re.search(r"[dmyhs]", code))


def _read_date_styles(zf: zipfile.ZipFile, names: set[str], rels: dict) -> set[int]:
    """Indexes (``s=`` attribute) of cell formats that display dates.

    Needed because Excel stores a typed date such as 2026-12-05 as a serial
    number; without this the user's edits to a date column would read back as
    "46361".
    """
    target = "xl/styles.xml"
    for t, _ext in rels.values():
        if t.endswith("styles.xml"):
            target = t
    if target not in names:
        return set()
    root = _parse_xml(zf, target)
    custom: dict[int, str] = {}
    numfmts = _child(root, "numFmts")
    for nf in _children(numfmts, "numFmt") if numfmts is not None else []:
        try:
            custom[int(nf.get("numFmtId", ""))] = nf.get("formatCode", "")
        except ValueError:
            continue
    xfs = _child(root, "cellXfs")
    out: set[int] = set()
    for idx, xf in enumerate(_children(xfs, "xf") if xfs is not None else []):
        try:
            fid = int(xf.get("numFmtId", "0"))
        except ValueError:
            continue
        if fid in _BUILTIN_DATE_FMTS or (fid in custom and _is_date_format(custom[fid])):
            out.add(idx)
    return out


def col_index(letters: str) -> int:
    """'A' -> 0, 'Z' -> 25, 'AA' -> 26."""
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def col_letters(index: int) -> str:
    """0 -> 'A', 26 -> 'AA'."""
    s = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        s = chr(65 + rem) + s
    return s


_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")


def _parse_ref(ref: str) -> tuple[int, int] | None:
    """'C5' -> (row_index 4, col_index 2)."""
    m = _REF_RE.match(ref.strip())
    if not m:
        return None
    return int(m.group(2)) - 1, col_index(m.group(1))


_HYPERLINK_FN = re.compile(
    r'HYPERLINK\(\s*"((?:[^"]|"")*)"\s*(?:,\s*"((?:[^"]|"")*)")?', re.IGNORECASE
)


def _format_number(raw: str) -> str:
    try:
        f = float(raw)
    except ValueError:
        return raw
    if math.isfinite(f) and f.is_integer() and abs(f) < 1e15:
        return str(int(f))
    return raw.strip()


def _format_date(raw: str) -> str:
    try:
        serial = float(raw)
        base = dt.datetime(1899, 12, 30) + dt.timedelta(days=serial)
    except (ValueError, OverflowError):
        return raw
    if base.hour == 0 and base.minute == 0 and base.second == 0:
        return base.date().isoformat()
    return base.replace(microsecond=0).isoformat(sep=" ")


def _read_cell(c: ET.Element, shared: list[str], date_styles: set[int]) -> Cell:
    ctype = c.get("t", "n")
    v_el, f_el, is_el = _child(c, "v"), _child(c, "f"), _child(c, "is")
    v = v_el.text if v_el is not None and v_el.text is not None else ""
    if ctype == "s":
        try:
            value = shared[int(v)]
        except (ValueError, IndexError):
            value = ""
    elif ctype == "inlineStr":
        value = _si_text(is_el) if is_el is not None else ""
    elif ctype == "b":
        value = "TRUE" if v.strip() in ("1", "true") else "FALSE"
    elif ctype in ("str", "e"):
        value = v
    elif ctype == "d":  # ISO 8601 date stored directly
        value = v
    else:
        style = c.get("s")
        if v.strip() and style and style.isdigit() and int(style) in date_styles:
            value = _format_date(v)
        else:
            value = _format_number(v) if v.strip() else ""
    hyperlink = ""
    if f_el is not None and f_el.text:
        m = _HYPERLINK_FN.search(f_el.text)
        if m:
            hyperlink = m.group(1).replace('""', '"')
            if not value and m.group(2) is not None:
                value = m.group(2).replace('""', '"')
    return Cell(value, hyperlink)


def _read_sheet(
    zf: zipfile.ZipFile, member: str, shared: list[str], date_styles: set[int]
) -> list[list[Cell]]:
    root = _parse_xml(zf, member)
    grid: dict[int, dict[int, Cell]] = {}
    sheet_data = _child(root, "sheetData")
    next_row = 0
    for row_el in _children(sheet_data, "row") if sheet_data is not None else []:
        r_attr = row_el.get("r")
        row_idx = int(r_attr) - 1 if r_attr and r_attr.isdigit() else next_row
        next_row = row_idx + 1
        cells = grid.setdefault(row_idx, {})
        next_col = 0
        for c in _children(row_el, "c"):
            pos = _parse_ref(c.get("r", ""))
            col_idx = pos[1] if pos else next_col
            next_col = col_idx + 1
            cells[col_idx] = _read_cell(c, shared, date_styles)

    _apply_hyperlinks(zf, member, root, grid)

    filled = [r for r, cells in grid.items() if any(c.value or c.hyperlink for c in cells.values())]
    if not filled:
        return []
    last_row = max(filled)  # trailing formatted-but-empty rows are dropped
    rows: list[list[Cell]] = []
    for r in range(last_row + 1):
        cells = grid.get(r, {})
        width = (max(cells) + 1) if cells else 0
        rows.append([cells.get(i, Cell("")) for i in range(width)])
    return rows


def _apply_hyperlinks(
    zf: zipfile.ZipFile, member: str, root: ET.Element, grid: dict[int, dict[int, Cell]]
) -> None:
    hl_parent = _child(root, "hyperlinks")
    if hl_parent is None:
        return
    rels_member = posixpath.join(posixpath.dirname(member), "_rels", posixpath.basename(member) + ".rels")
    rels = _read_rels(zf, rels_member, base=posixpath.dirname(member))
    for hl in _children(hl_parent, "hyperlink"):
        rid = _attr(hl, "id")
        target = ""
        if rid and rid in rels:
            target = rels[rid][0]
        elif hl.get("location"):
            target = "#" + hl.get("location", "")  # in-workbook link, never an http URL
        if not target:
            continue
        ref = hl.get("ref", "")
        start_s, _, end_s = ref.partition(":")
        start = _parse_ref(start_s)
        end = _parse_ref(end_s) if end_s else start
        if not start or not end:
            continue
        r0, r1 = sorted((start[0], end[0]))
        c0, c1 = sorted((start[1], end[1]))
        if (r1 - r0 + 1) * (c1 - c0 + 1) > MAX_HYPERLINK_CELLS:
            continue
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                cell = grid.setdefault(r, {}).setdefault(c, Cell(""))
                cell.hyperlink = target


# =============================================================================
# Writing
# =============================================================================

# XML 1.0 forbids most control characters (and lone surrogates); Excel then
# reports the file as corrupt, so strip them from every string.
_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_SAFE_URL_SCHEMES = {"http", "https", "mailto"}
_MAX_URL_LEN = 2000  # Excel drops hyperlinks longer than 2079 chars


def _clean_str(s: str) -> str:
    # Strip BEFORE escaping, otherwise "\x00=1+1" would lose its guard apostrophe.
    s = _ILLEGAL_XML.sub("", s)
    s = escape_cell(s)
    return s[:MAX_CELL_CHARS]


def _safe_url(url: str) -> str | None:
    url = _ILLEGAL_XML.sub("", url).strip()
    if not url or len(url) > _MAX_URL_LEN or re.search(r"\s", url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in _SAFE_URL_SCHEMES:
        return None
    if parts.scheme.lower() != "mailto" and not parts.netloc:
        return None
    return url


def _sheet_names(names: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = _BAD_SHEET_CHARS.sub("", _ILLEGAL_XML.sub("", raw)).strip().strip("'")[:31] or "Sheet"
        base, n = name, 1
        while name.lower() in seen:
            n += 1
            suffix = f" ({n})"
            name = base[: 31 - len(suffix)] + suffix
        seen.add(name.lower())
        out.append(name)
    return out


_STYLE_NORMAL, _STYLE_HEADER, _STYLE_LINK = 0, 1, 2

_STYLES_XML = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="{NS_MAIN}">
<fonts count="3">
<font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font>
<font><u/><sz val="11"/><color rgb="FF0563C1"/><name val="Calibri"/></font>
</fonts>
<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="3">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def _text_of(value: CellInput) -> str:
    if isinstance(value, Link):
        return value.text
    if value is None or isinstance(value, bool):
        return ""
    return str(value)


def _column_widths(rows: list[list[CellInput]]) -> list[float]:
    widths: list[float] = []
    for row in rows[:1000]:
        for i, v in enumerate(row):
            longest = max((len(line) for line in _text_of(v).splitlines()), default=0)
            if i >= len(widths):
                widths.append(0)
            widths[i] = max(widths[i], longest)
    return [min(60.0, max(8.0, w + 2.0)) for w in widths]


def _build_sheet_xml(
    rows: list[list[CellInput]], *, selected: bool
) -> tuple[bytes, list[str]]:
    """Return (sheet XML, hyperlink URLs in rId order: rId1 = urls[0], ...)."""
    ET.register_namespace("", NS_MAIN)
    ET.register_namespace("r", NS_REL)
    root = ET.Element(f"{{{NS_MAIN}}}worksheet")
    ncols = max((len(r) for r in rows), default=0)
    nrows = len(rows)

    if nrows and ncols:
        ET.SubElement(root, f"{{{NS_MAIN}}}dimension", ref=f"A1:{col_letters(ncols - 1)}{nrows}")
        views = ET.SubElement(root, f"{{{NS_MAIN}}}sheetViews")
        view = ET.SubElement(views, f"{{{NS_MAIN}}}sheetView", workbookViewId="0")
        if selected:
            view.set("tabSelected", "1")
        ET.SubElement(
            view, f"{{{NS_MAIN}}}pane",
            ySplit="1", topLeftCell="A2", activePane="bottomLeft", state="frozen",
        )
        ET.SubElement(view, f"{{{NS_MAIN}}}selection", pane="bottomLeft")
    ET.SubElement(root, f"{{{NS_MAIN}}}sheetFormatPr", defaultRowHeight="15")

    widths = _column_widths(rows)
    if widths:
        cols = ET.SubElement(root, f"{{{NS_MAIN}}}cols")
        for i, w in enumerate(widths, start=1):
            ET.SubElement(cols, f"{{{NS_MAIN}}}col", min=str(i), max=str(i), width=f"{w:.1f}", customWidth="1")

    data = ET.SubElement(root, f"{{{NS_MAIN}}}sheetData")
    urls: list[str] = []
    link_refs: list[tuple[str, int]] = []  # (cell ref, rId number)
    for r_idx, row in enumerate(rows, start=1):
        row_el = ET.SubElement(data, f"{{{NS_MAIN}}}row", r=str(r_idx))
        for c_idx, value in enumerate(row):
            ref = f"{col_letters(c_idx)}{r_idx}"
            style = _STYLE_HEADER if r_idx == 1 else _STYLE_NORMAL
            if isinstance(value, Link):
                text = _clean_str(value.text)
                url = _safe_url(value.url)
                if url and text:
                    urls.append(url)
                    link_refs.append((ref, len(urls)))
                    style = _STYLE_LINK
                if not text:
                    continue
                _add_string_cell(row_el, ref, text, style)
            elif isinstance(value, bool):
                c = ET.SubElement(row_el, f"{{{NS_MAIN}}}c", r=ref, t="b")
                if style:
                    c.set("s", str(style))
                ET.SubElement(c, f"{{{NS_MAIN}}}v").text = "1" if value else "0"
            elif isinstance(value, (int, float)):
                if isinstance(value, float) and not math.isfinite(value):
                    continue
                c = ET.SubElement(row_el, f"{{{NS_MAIN}}}c", r=ref)
                if style:
                    c.set("s", str(style))
                ET.SubElement(c, f"{{{NS_MAIN}}}v").text = repr(value)
            elif isinstance(value, str):
                text = _clean_str(value)
                if text:
                    _add_string_cell(row_el, ref, text, style)
            # None -> no cell

    if nrows and ncols:
        ET.SubElement(root, f"{{{NS_MAIN}}}autoFilter", ref=f"A1:{col_letters(ncols - 1)}{nrows}")
    if link_refs:
        hl = ET.SubElement(root, f"{{{NS_MAIN}}}hyperlinks")
        for ref, n in link_refs:
            ET.SubElement(hl, f"{{{NS_MAIN}}}hyperlink", {"ref": ref, f"{{{NS_REL}}}id": f"rId{n}"})
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return xml, urls


def _add_string_cell(row_el: ET.Element, ref: str, text: str, style: int) -> None:
    c = ET.SubElement(row_el, f"{{{NS_MAIN}}}c", r=ref, t="inlineStr")
    if style:
        c.set("s", str(style))
    is_el = ET.SubElement(c, f"{{{NS_MAIN}}}is")
    t = ET.SubElement(is_el, f"{{{NS_MAIN}}}t")
    t.text = text
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _rels_xml(entries: list[tuple[str, str, str, bool]]) -> bytes:
    ET.register_namespace("", NS_PKG_REL)
    root = ET.Element(f"{{{NS_PKG_REL}}}Relationships")
    for rid, rtype, target, external in entries:
        el = ET.SubElement(root, f"{{{NS_PKG_REL}}}Relationship", Id=rid, Type=rtype, Target=target)
        if external:
            el.set("TargetMode", "External")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def write_xlsx(path: str | Path, sheets: dict[str, list[list[CellInput]]]) -> None:
    """Write ``sheets`` ({name: rows}) to ``path`` atomically.

    Row 1 is treated as the header (bold, frozen, autofiltered).
    """
    path = Path(path)
    if not sheets:
        sheets = {"Sheet1": []}
    names = _sheet_names(list(sheets))
    all_rows = list(sheets.values())

    ct = ET.Element("Types", xmlns="http://schemas.openxmlformats.org/package/2006/content-types")
    ET.SubElement(ct, "Default", Extension="rels", ContentType="application/vnd.openxmlformats-package.relationships+xml")
    ET.SubElement(ct, "Default", Extension="xml", ContentType="application/xml")
    ET.SubElement(ct, "Override", PartName="/xl/workbook.xml", ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml")
    ET.SubElement(ct, "Override", PartName="/xl/styles.xml", ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml")
    for i in range(1, len(names) + 1):
        ET.SubElement(ct, "Override", PartName=f"/xl/worksheets/sheet{i}.xml", ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml")

    ET.register_namespace("", NS_MAIN)
    ET.register_namespace("r", NS_REL)
    wb = ET.Element(f"{{{NS_MAIN}}}workbook")
    ET.SubElement(wb, f"{{{NS_MAIN}}}bookViews").append(ET.Element(f"{{{NS_MAIN}}}workbookView"))
    sheets_el = ET.SubElement(wb, f"{{{NS_MAIN}}}sheets")
    for i, name in enumerate(names, start=1):
        ET.SubElement(sheets_el, f"{{{NS_MAIN}}}sheet", {"name": name, "sheetId": str(i), f"{{{NS_REL}}}id": f"rId{i}"})

    wb_rels = [(f"rId{i}", REL_WORKSHEET, f"worksheets/sheet{i}.xml", False) for i in range(1, len(names) + 1)]
    wb_rels.append((f"rId{len(names) + 1}", REL_STYLES, "styles.xml", False))

    members: list[tuple[str, bytes]] = [
        ("[Content_Types].xml", ET.tostring(ct, encoding="utf-8", xml_declaration=True)),
        ("_rels/.rels", _rels_xml([("rId1", NS_REL + "/officeDocument", "xl/workbook.xml", False)])),
        ("xl/workbook.xml", ET.tostring(wb, encoding="utf-8", xml_declaration=True)),
        ("xl/_rels/workbook.xml.rels", _rels_xml(wb_rels)),
        ("xl/styles.xml", _STYLES_XML.encode("utf-8")),
    ]
    for i, rows in enumerate(all_rows, start=1):
        xml, urls = _build_sheet_xml(rows, selected=(i == 1))
        members.append((f"xl/worksheets/sheet{i}.xml", xml))
        if urls:
            members.append((
                f"xl/worksheets/_rels/sheet{i}.xml.rels",
                _rels_xml([(f"rId{n}", REL_HYPERLINK, u, True) for n, u in enumerate(urls, start=1)]),
            ))

    _atomic_zip(path, members)


def _atomic_zip(path: Path, members: list[tuple[str, bytes]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in members:
                zf.writestr(name, data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
