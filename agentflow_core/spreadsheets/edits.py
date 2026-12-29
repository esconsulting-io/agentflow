"""Apply one edit to sparse inputs inside the bounded calculation process."""

from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter

from agentflow_core.spreadsheets.models import MAX_COLUMNS, MAX_ROWS, WorkbookInput


def _address(row: int, column: int) -> str:
    if row > MAX_ROWS or column > MAX_COLUMNS:
        raise ValueError("Edit exceeds the worksheet limits.")
    return f"{get_column_letter(column)}{row}"


def _fill(cells: dict, source: str, target: str) -> None:
    row, column = coordinate_to_tuple(source)
    end_row, end_column = coordinate_to_tuple(target)
    _address(end_row, end_column)
    if (row == end_row) == (column == end_column) or source not in cells:
        raise ValueError("Fill from an existing cell along one axis.")
    cell = cells[source]
    translator = Translator(cell["formula"], origin=source) if "formula" in cell else None
    while (row, column) != (end_row, end_column):
        row += (row < end_row) - (row > end_row)
        column += (column < end_column) - (column > end_column)
        address = _address(row, column)
        try:
            cells[address] = {**cell, "formula": translator.translate_formula(address)} if translator else cell
        except TranslatorError as exc:
            raise ValueError("Fill moves a reference outside the sheet.") from exc


def _shift(model, sheets: list, index: int, edit: dict) -> None:
    rows = edit["axis"] == "row"
    position = edit["index"]
    delete = edit["kind"] == "delete"
    if position > (MAX_ROWS if rows else MAX_COLUMNS):
        raise ValueError("Invalid edit position.")
    # IronCalc tracks references across sheets. Preserve the original literal types and presentation separately.
    for i, sheet in enumerate(sheets):
        for address, cell in sheet["cells"].items():
            if "formula" in cell:
                model.set_user_input(i, *coordinate_to_tuple(address), cell["formula"])
    if rows:
        operation = model.delete_rows if delete else model.insert_rows
    else:
        operation = model.delete_columns if delete else model.insert_columns
    operation(index, position, 1)

    def shift(number: int) -> int:
        return number if number < position else number + (-1 if delete else 1)

    sizes = "row_heights" if rows else "column_widths"
    if sizes in sheets[index]:
        sheets[index][sizes] = {
            str(shift(int(k))): v for k, v in sheets[index][sizes].items() if not delete or int(k) != position
        }
    hidden = "hidden_rows" if rows else "hidden_columns"
    if hidden in sheets[index]:
        sheets[index][hidden] = [shift(n) for n in sheets[index][hidden] if not delete or n != position]
    for i, sheet in enumerate(sheets):
        moved = {}
        for address, cell in sheet["cells"].items():
            row, column = coordinate_to_tuple(address)
            if i == index:
                if delete and (row if rows else column) == position:
                    continue
                if rows:
                    row = shift(row)
                else:
                    column = shift(column)
            if "formula" in cell:
                formula = model.get_cell_formula(i, row, column)
                if not formula or any(t.subtype != "TEXT" and "#REF!" in t.value for t in Tokenizer(formula).items):
                    raise ValueError("Edit breaks a formula reference.")
                cell["formula"] = formula
            moved[_address(row, column)] = cell
        sheet["cells"] = moved


def apply_edit(model, workbook: dict) -> dict:
    edit = workbook.pop("edit")
    sheets = workbook["sheets"]
    index = [sheet["name"] for sheet in sheets].index(edit["sheet"])
    if edit["kind"] == "fill":
        _fill(sheets[index]["cells"], edit["source"], edit["target"])
    else:
        _shift(model, sheets, index, edit)
    validated = WorkbookInput.model_validate(workbook)
    if len(validated.model_dump_json().encode()) > 2_000_000:
        raise ValueError("Edit exceeds the workbook size limit.")
    return validated.model_dump()
