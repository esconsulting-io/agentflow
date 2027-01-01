"""Explicit workbook inputs, separate from the server-calculated snapshot."""

import re
from typing import Annotated, Literal

from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

MAX_ROWS = 1000
MAX_COLUMNS = 50
MAX_CELLS = 20_000
CellAddress = Annotated[str, Field(pattern=r"^[A-Z]{1,2}[1-9][0-9]{0,3}$")]
Scalar = StrictStr | StrictBool | StrictInt | StrictFloat | None


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


HexColor = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
BorderSide = Literal["left", "top", "right", "bottom"]
FontName = Literal["Arial", "Calibri", "Georgia", "Times New Roman", "Courier New", "Verdana"]
DimensionKey = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,3}$")]


class CellPresentation(_Model):
    number_format: str = Field(default="General", min_length=1, max_length=100)
    bold: bool = Field(default=False, strict=True)
    italic: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    underline: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    wrap: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    font_size: StrictInt | None = Field(default=None, ge=8, le=36, exclude_if=lambda v: v is None)
    font_name: FontName | None = Field(default=None, exclude_if=lambda v: v is None)
    font_color: HexColor | None = Field(default=None, exclude_if=lambda v: v is None)
    fill: HexColor | None = Field(default=None, exclude_if=lambda v: v is None)
    borders: list[BorderSide] = Field(default_factory=list, max_length=4, exclude_if=lambda v: not v)


class ValueCell(CellPresentation):
    value: Scalar

    @field_validator("value")
    @classmethod
    def exact_integer(cls, value: Scalar) -> Scalar:
        if isinstance(value, int) and abs(value) > 2**53 - 1:
            raise ValueError("Supply integers outside the safe range as text to preserve every digit.")
        return value


class FormulaCell(CellPresentation):
    formula: str = Field(min_length=2, max_length=4096, pattern=r"^=")

    @field_validator("formula")
    @classmethod
    def local_formula(cls, formula: str) -> str:
        # Inspect every branch, including formulas the calculation engine short-circuits.
        try:
            tokens = Tokenizer(formula).items
        except TokenizerError as exc:
            raise ValueError("Calculation rejected: formula syntax is not supported.") from exc
        for token in tokens:
            if token.type == "FUNC" and token.subtype == "OPEN":
                function = token.value[:-1].upper().removeprefix("_XLFN.").removeprefix("_XLWS.")
                if function in {
                    "WEBSERVICE",
                    "FILTERXML",
                    "HYPERLINK",
                    "IMAGE",
                    "RTD",
                    "STOCKHISTORY",
                    "SQL.REQUEST",
                    "CALL",
                    "REGISTER",
                    "REGISTER.ID",
                    "EXEC",
                    "RUN",
                    "EVALUATE",
                }:
                    raise ValueError("Calculation rejected: external content and macro functions are not supported.")
            if (
                token.type == "OPERAND"
                and token.subtype == "RANGE"
                and ("[" in token.value or "]" in token.value or "|" in re.sub(r"'(?:[^']|'')*'", "", token.value))
            ):
                raise ValueError("Calculation rejected: external workbook and DDE references are not supported.")
        return formula


class Worksheet(_Model):
    name: str = Field(min_length=1, max_length=31, pattern=r"^[^\[\]:*?/\\]+$")
    hidden_rows: list[Annotated[StrictInt, Field(ge=1, le=MAX_ROWS)]] = Field(
        default_factory=list, max_length=MAX_ROWS, exclude_if=lambda v: not v
    )
    hidden_columns: list[Annotated[StrictInt, Field(ge=1, le=MAX_COLUMNS)]] = Field(
        default_factory=list, max_length=MAX_COLUMNS, exclude_if=lambda v: not v
    )
    column_widths: dict[DimensionKey, Annotated[StrictInt, Field(ge=64, le=1200)]] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    row_heights: dict[DimensionKey, Annotated[StrictInt, Field(ge=24, le=400)]] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    cells: dict[CellAddress, ValueCell | FormulaCell] = Field(max_length=5000)

    @model_validator(mode="after")
    def bounded_cells(self) -> "Worksheet":
        if self.name != self.name.strip() or self.name.startswith("'") or self.name.endswith("'"):
            raise ValueError("Use an exact worksheet name without outer whitespace or apostrophes.")
        if any(int(k) > MAX_COLUMNS for k in self.column_widths) or any(int(k) > MAX_ROWS for k in self.row_heights):
            raise ValueError("Worksheet dimensions exceed the workbook limits.")
        for address in self.cells:
            letters = address.rstrip("0123456789")
            row = address[len(letters) :]
            column = 0
            for letter in letters:
                column = column * 26 + ord(letter) - ord("A") + 1
            if int(row) > MAX_ROWS or column > MAX_COLUMNS:
                raise ValueError(f"Cell {address} exceeds the {MAX_ROWS}-row, {MAX_COLUMNS}-column workbook limit.")
        return self


class AxisEdit(_Model):
    kind: Literal["insert", "delete"]
    sheet: StrictStr
    axis: Literal["row", "column"]
    index: StrictInt = Field(ge=1, le=MAX_ROWS)


class FillEdit(_Model):
    kind: Literal["fill"]
    sheet: StrictStr
    source: CellAddress
    target: CellAddress


class WorkbookInput(_Model):
    edit: AxisEdit | FillEdit | None = Field(default=None, discriminator="kind", exclude_if=lambda v: v is None)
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
