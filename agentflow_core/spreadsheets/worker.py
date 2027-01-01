"""Bounded calculation process. Receives validated JSON, never code or uploaded workbooks."""

import base64
import json
import resource
import sys

from agentflow_core.spreadsheets.edits import apply_edit
from agentflow_core.spreadsheets.models import MAX_CELLS, MAX_COLUMNS, MAX_ROWS


def _model(workbook: dict):
    import ironcalc  # noqa: PLC0415  # LAYER-1[optional-sdk]: only the calculation process needs IronCalc

    model = ironcalc.create(workbook["title"], "en", "UTC", "en")
    # Create every sheet before entering any cross-sheet formula.
    model.rename_sheet(0, workbook["sheets"][0]["name"])
    for sheet in workbook["sheets"][1:]:
        model.add_sheet(sheet["name"])
    return model


def calculate(workbook: dict) -> dict:
    import ironcalc  # noqa: PLC0415  # LAYER-1[optional-sdk]: only the calculation process needs IronCalc

    edited = "edit" in workbook
    if edited:
        workbook = apply_edit(_model(workbook), workbook)
    model = _model(workbook)
    bounds = []
    for index, sheet in enumerate(workbook["sheets"]):
        for row in sheet.get("hidden_rows", []):
            model.set_row_hidden(index, row, True)
        for column in sheet.get("hidden_columns", []):
            model.set_column_hidden(index, column, True)
        # IronCalc 0.9 exports widths in ninths of a character and heights at 0.64 pt per unit.
        # Keep the persisted sizes in CSS pixels (96 px per 72 pt).
        max_row, max_column = 1, 1
        for key, width in sheet.get("column_widths", {}).items():
            model.set_column_width(index, int(key), width)
            max_column = max(max_column, int(key))
        for key, height in sheet.get("row_heights", {}).items():
            model.set_row_height(index, int(key), height * 0.75 / 0.64)
            max_row = max(max_row, int(key))
        for address, cell in sheet["cells"].items():
            letters = address.rstrip("0123456789")
            column = ironcalc.column_number_from_name(letters)
            row = int(address[len(letters) :])
            max_row, max_column = max(max_row, row), max(max_column, column)
            if "formula" in cell:
                model.set_user_input(index, row, column, cell["formula"])
            elif isinstance(cell["value"], bool):
                model.update_cell_with_bool(index, row, column, cell["value"])
            elif isinstance(cell["value"], (int, float)):
                model.update_cell_with_number(index, row, column, cell["value"])
            elif isinstance(cell["value"], str):
                model.update_cell_with_text(index, row, column, cell["value"])
            style = model.get_cell_style(index, row, column)
            style["num_fmt"] = cell["number_format"]
            font = style["font"]
            font["b"] = cell["bold"]
            for key, field in (
                ("italic", "i"),
                ("underline", "u"),
                ("font_size", "sz"),
                ("font_color", "color"),
                ("font_name", "name"),
            ):
                if key in cell:
                    font[field] = cell[key]
            if "font_name" in cell:
                font["scheme"] = "none"
            if "fill" in cell:
                style["fill"] = {"color": cell["fill"]}
            if cell.get("wrap"):
                style["alignment"] = {"wrap_text": True}
            if "borders" in cell:
                style["border"] = {side: {"style": "thin", "color": "#475569"} for side in cell["borders"]}
            model.set_cell_style(index, row, column, style)
        bounds.append((max_row, max_column))
    model.evaluate()
    sheets, errors, cell_count, text_size = [], [], 0, 0
    for index, sheet in enumerate(workbook["sheets"]):
        _, row_count, _, column_count = model.get_sheet_dimensions(index)
        row_count, column_count = max(row_count, bounds[index][0]), max(column_count, bounds[index][1])
        cell_count += row_count * column_count
        if row_count > MAX_ROWS or column_count > MAX_COLUMNS or cell_count > MAX_CELLS:
            return {"error": "Calculated ranges exceed 1000 rows, 50 columns or 20000 visible cells."}
        cells = {}
        for row in range(1, row_count + 1):
            for column in range(1, column_count + 1):
                if model.is_empty_cell(index, row, column):
                    continue
                address = f"{ironcalc.column_name_from_number(column)}{row}"
                value = model.get_cell_value(index, row, column)
                display = model.get_formatted_cell_value(index, row, column)
                if len(display) > 100_000 or isinstance(value, str) and len(value) > 100_000:
                    return {"error": f"Calculated cell {sheet['name']}!{address} exceeds the cell size limit."}
                text_size += len(display) + (len(value) if isinstance(value, str) else 0)
                if text_size > 2_000_000:
                    return {"error": "Calculated values exceed the 2 MB display limit."}
                if model.get_cell_type(index, row, column) == ironcalc.CellType.ErrorValue:
                    errors.append(f"{sheet['name']}!{address}: {value}")
                cells[address] = {"value": value, "display": display}
        sheets.append({"name": sheet["name"], "row_count": row_count, "column_count": column_count, "cells": cells})
    if errors:
        return {"error": "Calculation rejected: " + "; ".join(errors[:10]) + ". Correct the formulas before saving."}
    # Export this evaluated snapshot, including formula caches, so downloads match the displayed values.
    xlsx = base64.b64encode(model.to_xlsx()).decode("ascii")
    if len(xlsx) > 2_000_000:
        return {"error": "Calculated workbook exceeds the export size limit."}
    return {
        **({"workbook": workbook} if edited else {}),
        "engine": "ironcalc",
        "engine_version": "0.9.0",
        "sheets": sheets,
        "xlsx_base64": xlsx,
    }


if __name__ == "__main__":
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (10, 10))

    import ironcalc

    try:
        result = calculate(json.loads(sys.stdin.read(2_000_001)))
    except (ValueError, ironcalc.WorkbookError):
        result = {"error": "Workbook could not be calculated. Check its formulas and cell formats."}
    print(json.dumps(result, allow_nan=False, ensure_ascii=False))
