"""Placeholder for a Google Sheets backend (not implemented, local xlsx is used).

To swap the local workbook for a live Google Sheet later, implement the three
methods below and have the CLI pick the backend from settings. Keep the contract
the same as sheets/sync.py: read company rows (with embedded links resolved),
write the Jobs/Applications/Companies tabs, read user edits back. Every string
written must still go through ``sheets.safety.escape_cell``.

Sketch with gspread and a service account (nothing here is installed or run;
do ``pip install gspread google-auth`` yourself if you go this way, and keep the
key file out of the repo, referenced via an env var, never in code):

    def _client():
        import gspread  # lazy import: only needed for this backend
        return gspread.service_account(filename=os.environ["GSHEETS_KEY_FILE"])

    sheet = _client().open_by_key(sheet_id)
    values = sheet.worksheet("Companies").get_all_values()

Embedded links: values only give the visible text. To get the link attached to a
cell, call the Sheets API spreadsheets.get with ``includeGridData=true`` and read
``sheets[].data[].rowData[].values[].hyperlink`` (re-verify field names against
the current Sheets API docs before relying on them).
"""

from __future__ import annotations

from typing import Any


class GoogleSheetsBackend:
    """Same operations as sheets/sync.py, against a Google Sheet."""

    def __init__(self, sheet_id: str, key_file_env: str = "GSHEETS_KEY_FILE"):
        self.sheet_id = sheet_id
        self.key_file_env = key_file_env

    def read_company_rows(self) -> list[dict[str, str]]:
        raise NotImplementedError("Google Sheets backend is not implemented yet")

    def write_tabs(self, tabs: dict[str, list[list[Any]]]) -> None:
        raise NotImplementedError("Google Sheets backend is not implemented yet")

    def read_tab(self, name: str) -> list[dict[str, str]]:
        raise NotImplementedError("Google Sheets backend is not implemented yet")
