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


async def test_formatting_survives_recalculation_and_moves_with_inserted_columns():
    style = {
        "bold": True,
        "italic": True,
        "underline": True,
        "font_size": 16,
        "font_name": "Georgia",
        "font_color": "#102030",
        "fill": "#FFF0AA",
        "wrap": True,
        "borders": ["top", "left"],
        "number_format": "0.00%",
    }
    sheet = {
        "name": "Plan",
        "cells": {"A1": {"value": 0.25}, "B1": {"formula": "=A1*2", **style}, "C1": {"value": None, "fill": "#123456"}},
        "column_widths": {"2": 180},
        "row_heights": {"1": 40},
    }
    result = await prepare_spreadsheet(
        {"title": "Demo", "sheets": [sheet], "edit": {"kind": "insert", "sheet": "Plan", "axis": "column", "index": 1}}
    )
    result.pop("calculation")
    saved = await prepare_spreadsheet(result)
    snapshot = saved["calculation"]
    assert snapshot["sheets"][0]["cells"]["C1"]["display"] == "50.00%"
    data = base64.b64decode(snapshot["xlsx_base64"])
    ws = load_workbook(BytesIO(data)).active
    c = ws["C1"]
    assert c.value == "=B1*2"
    assert load_workbook(BytesIO(data), data_only=True).active["C1"].value == 0.5
    assert c.font.bold and c.font.italic and c.font.underline == "single"
    assert (c.font.name, c.font.sz, c.font.color.rgb) == ("Georgia", 16, "FF102030")
    assert c.fill.fgColor.rgb == "FFFFF0AA" and c.alignment.wrap_text and c.number_format == "0.00%"
    assert c.border.top.style == c.border.left.style == "thin"
    assert not c.border.bottom or not c.border.bottom.style
    assert ws["D1"].fill.fgColor.rgb == "FF123456"
    assert ws.column_dimensions["C"].width == 20
    assert ws.row_dimensions[1].height == 30
