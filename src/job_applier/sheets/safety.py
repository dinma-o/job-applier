"""Spreadsheet formula-injection protection.

Job titles, company names and LLM text come from the internet. A cell that
starts with ``=``, ``+``, ``-``, ``@`` (or a tab/CR) is run as a formula by Excel,
Numbers and Google Sheets, which can exfiltrate data via HYPERLINK/IMPORTXML or
run commands via DDE in old Excel. Every string written to a sheet or CSV goes
through ``escape_cell`` first.
"""

from __future__ import annotations

from typing import Any

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def escape_cell(value: Any) -> Any:
    """Prefix risky strings with an apostrophe; leave numbers/bools/None alone."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def unescape_cell(value: str) -> str:
    """Reverse ``escape_cell`` when reading our own sheets back in."""
    if value.startswith("'") and value[1:2] and value[1] in "=+-@\t\r":
        return value[1:]
    return value
