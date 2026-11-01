"""Export the evaluated snapshot; never recalculate volatile formulas during download."""

import base64

from framework.spreadsheets.models import SpreadsheetContent

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def workbook_xlsx(content: dict) -> bytes:
    workbook = SpreadsheetContent.model_validate(content)
    if workbook.calculation is None:
        raise ValueError("Spreadsheet has no calculated snapshot.")
    return base64.b64decode(workbook.calculation.xlsx_base64, validate=True)
