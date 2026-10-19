"""Explicit workbook inputs, separate from the server-calculated snapshot."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator

MAX_ROWS = 1000
MAX_COLUMNS = 50
MAX_CELLS = 20_000
CellAddress = Annotated[str, Field(pattern=r"^[A-Z]{1,2}[1-9][0-9]{0,3}$")]
Scalar = StrictStr | StrictBool | StrictInt | StrictFloat | None


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CellPresentation(_Model):
    number_format: str = Field(default="General", min_length=1, max_length=100)
    bold: bool = Field(default=False, strict=True)


class ValueCell(CellPresentation):
    value: Scalar


class FormulaCell(CellPresentation):
    formula: str = Field(min_length=2, max_length=4096, pattern=r"^=")


class Worksheet(_Model):
    name: str = Field(min_length=1, max_length=31, pattern=r"^[^\[\]:*?/\\]+$")
    cells: dict[CellAddress, ValueCell | FormulaCell] = Field(min_length=1, max_length=5000)

    @model_validator(mode="after")
    def bounded_cells(self) -> "Worksheet":
        if self.name != self.name.strip() or self.name.startswith("'") or self.name.endswith("'"):
            raise ValueError("Use an exact worksheet name without outer whitespace or apostrophes.")
        for address in self.cells:
            letters = address.rstrip("0123456789")
            row = address[len(letters) :]
            column = 0
            for letter in letters:
                column = column * 26 + ord(letter) - ord("A") + 1
            if int(row) > MAX_ROWS or column > MAX_COLUMNS:
                raise ValueError(f"Cell {address} exceeds the {MAX_ROWS}-row, {MAX_COLUMNS}-column workbook limit.")
        return self


class WorkbookInput(_Model):
    title: str = Field(min_length=1, max_length=200)
    sheets: list[Worksheet] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def bounded_workbook(self) -> "WorkbookInput":
        names = [sheet.name.casefold() for sheet in self.sheets]
        if len(set(names)) != len(names):
            raise ValueError("Worksheet names must be unique, including case.")
        if sum(len(sheet.cells) for sheet in self.sheets) > MAX_CELLS:
            raise ValueError(f"A workbook supports at most {MAX_CELLS} supplied cells.")
        return self


class CalculatedCell(_Model):
    value: Scalar
    display: str


class CalculatedSheet(_Model):
    name: str
    row_count: int = Field(ge=1, le=MAX_ROWS)
    column_count: int = Field(ge=1, le=MAX_COLUMNS)
    cells: dict[str, CalculatedCell]


class CalculationSnapshot(_Model):
    engine: Literal["ironcalc"]
    engine_version: Literal["0.9.0"]
    sheets: list[CalculatedSheet]
    xlsx_base64: str = Field(max_length=2_000_000)


class SpreadsheetContent(WorkbookInput):
    calculation: CalculationSnapshot | None = Field(default=None, json_schema_extra={"readOnly": True})
