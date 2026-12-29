"""Exercise the actual calculator, including its downloaded workbook."""

import base64
from io import BytesIO

from openpyxl import load_workbook
import pytest

from agentflow_core.spreadsheets.engine import SpreadsheetCalculationError, prepare_spreadsheet


async def test_edit_and_export_across_sheets():
    book = {
        "title": "Budget",
        "sheets": [
            {
                "name": "Data",
                "hidden_rows": [3],
                "hidden_columns": [2],
                "cells": {
                    "A1": {"value": 2},
                    "A2": {"value": 3},
                    "A3": {"value": 4},
                    "B2": {"formula": "=$A2*A$1", "bold": True},
                },
            },
            {"name": "Summary", "cells": {"A1": {"formula": "=SUM(Data!B2:B3)"}}},
        ],
    }
    for operation in [
        {"kind": "fill", "source": "B2", "target": "B3"},
        {"kind": "insert", "axis": "row", "index": 3},
        {"kind": "insert", "axis": "column", "index": 1},
        {"kind": "delete", "axis": "row", "index": 3},
    ]:
        book = await prepare_spreadsheet({**book, "edit": {"sheet": "Data", **operation}})
        assert "edit" not in book
        snapshot = book.pop("calculation")
    assert snapshot["sheets"][1]["cells"]["A1"]["value"] == 14
    file = load_workbook(BytesIO(base64.b64decode(snapshot["xlsx_base64"])))
    assert file["Data"]["C3"].value == "=$B3*B$1"
    assert file["Data"]["C3"].font.bold
    assert file["Data"].row_dimensions[3].hidden
    assert file["Data"].column_dimensions["C"].hidden
    assert file["Summary"]["A1"].value == "=SUM(Data!C2:C3)"


@pytest.mark.parametrize(
    "edit",
    [
        {"kind": "delete", "axis": "column", "index": 1},
        {"kind": "fill", "source": "B2", "target": "A2"},
        {"kind": "fill", "source": "B2", "target": "B1001"},
    ],
)
async def test_reject_invalid_edit(edit):
    with pytest.raises(SpreadsheetCalculationError):
        await prepare_spreadsheet(
            {
                "title": "Demo",
                "sheets": [{"name": "Data", "cells": {"A1": {"value": 4}, "B2": {"formula": "=IFERROR(A1,0)"}}}],
                "edit": {"sheet": "Data", **edit},
            }
        )


async def test_reverse_horizontal_fill_rebases_quoted_references():
    content = await prepare_spreadsheet(
        {
            "title": "Pricing",
            "sheets": [
                {"name": "Unit costs", "cells": {"B2": {"value": 2}, "C2": {"value": 3}}},
                {"name": "Totals", "cells": {"C1": {"formula": "='Unit costs'!C$2*10"}}},
            ],
            "edit": {"kind": "fill", "sheet": "Totals", "source": "C1", "target": "B1"},
        }
    )
    assert content["sheets"][1]["cells"]["B1"]["formula"] == "='Unit costs'!B$2*10"
    assert content["calculation"]["sheets"][1]["cells"]["B1"]["value"] == 20


async def test_identifiers_cannot_be_silently_rounded_in_excel():
    identifier = 12345678901234567
    cell = {"value": identifier}
    data = {"title": "Orders", "sheets": [{"name": "Orders", "cells": {"A1": cell}}]}
    with pytest.raises(SpreadsheetCalculationError, match="as text"):
        await prepare_spreadsheet(data)
    cell["value"] = str(identifier)
    saved = await prepare_spreadsheet(data)
    file = load_workbook(BytesIO(base64.b64decode(saved["calculation"]["xlsx_base64"])))
    assert file.active["A1"].value == str(identifier)
