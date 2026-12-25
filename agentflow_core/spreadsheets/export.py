"""Export the evaluated snapshot; never recalculate volatile formulas during download."""

import base64
import csv
import io
from typing import Any

from openpyxl.utils.cell import get_column_letter

from agentflow_core.spreadsheets.models import SpreadsheetContent

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_CONTENT_TYPE = "text/csv"


def escape_spreadsheet_formula(value: Any) -> Any:
    """Keep text cells literal when opened by spreadsheet applications."""
    if not isinstance(value, str) or not value or value.startswith("'"):
        return value
    stripped = value.lstrip()
    if value.startswith(("\t", "\r", "\n")) or (stripped and stripped[0] in "=+-@"):
        return f"'{value}"
    return value


def workbook_csv(content: dict, *, sheet_name: str | None = None) -> bytes:
    """Export one saved sheet's values, retaining empty cell coordinates."""
    workbook = SpreadsheetContent.model_validate(content)
    if workbook.calculation is None:
        raise ValueError("Spreadsheet has no calculated snapshot.")
    sheets = workbook.calculation.sheets
    if sheet_name is None:
        if len(sheets) != 1:
            raise ValueError("CSV exports one worksheet. Supply sheet_name for a multi-sheet workbook.")
        sheet = sheets[0]
    else:
        sheet = next((sheet for sheet in sheets if sheet.name == sheet_name), None)
        if sheet is None:
            raise ValueError(f"Worksheet {sheet_name!r} does not exist in the saved workbook.")
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    for row in range(1, sheet.row_count + 1):
        values = []
        for column in range(1, sheet.column_count + 1):
            cell = sheet.cells.get(f"{get_column_letter(column)}{row}")
            values.append(escape_spreadsheet_formula(cell.value) if cell is not None else None)
        writer.writerow(values)
    return output.getvalue().encode("utf-8")


def workbook_xlsx(content: dict) -> bytes:
    workbook = SpreadsheetContent.model_validate(content)
    if workbook.calculation is None:
        raise ValueError("Spreadsheet has no calculated snapshot.")
    return base64.b64decode(workbook.calculation.xlsx_base64, validate=True)
