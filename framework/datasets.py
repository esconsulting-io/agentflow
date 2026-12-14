"""Dataset column, value and period contracts shared by tools, reports and artifact renderers."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Literal, NamedTuple

from babel.numbers import list_currencies
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# Placeholder a summarizer writes into a ``view_tag`` summary field; replaced with the stored cache id.
CACHE_ID_TOKEN = "{cache_id}"

# Must stay in lockstep with the SPA's warehouse/data-view renderers.
ColumnTypeFamily = Literal["numeric", "string", "temporal", "boolean", "variant", "binary"]

# ISO 4217 codes (current and historical) from the CLDR data Babel ships.
ISO_4217_CODES: frozenset[str] = frozenset(list_currencies())

PROFILE_VALUE_CHARS = 80


class DatasetColumn(BaseModel):
    """One declared dataset column, as persisted on a data view."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1, description="Row key for this column.")
    type_family: ColumnTypeFamily | None = Field(description="Canonical type family; None when unmapped.")
    currency: str | None = Field(
        default=None, description="ISO 4217 code the source tool declares for a monetary numeric column."
    )

    @field_validator("currency")
    @classmethod
    def _iso_currency(cls, value: str | None) -> str | None:
        if value is not None and value not in ISO_4217_CODES:
            raise ValueError(f"{value!r} is not an ISO 4217 currency code")
        return value


@dataclass(frozen=True, slots=True)
class Dataset:
    rows: list[dict[str, Any]]
    columns: list[DatasetColumn]

    @property
    def column_names(self) -> list[str]:
        return [column.name for column in self.columns]


class DatasetPeriods(NamedTuple):
    """Declares that a dataset's rows are time periods, and where the tool reports their coverage.

    ``column`` is the row key holding each period label. ``start_key`` / ``end_key`` name the
    first and last dates the rows actually cover; ``partial_periods_key`` names the list of period
    labels the tool reports as not fully covered. ``requested_start_key`` / ``requested_end_key``,
    when declared, name the range the caller asked for; ``available_start_key`` / ``available_end_key``
    name the full range the source holds.
    """

    column: str
    start_key: str
    end_key: str
    partial_periods_key: str
    requested_start_key: str | None = None
    requested_end_key: str | None = None
    available_start_key: str | None = None
    available_end_key: str | None = None


class DatasetContractError(ValueError):
    """A declared dataset result does not match its own column schema."""


def _resolve_path(result: Any, path: str) -> Any:
    value = result
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            raise DatasetContractError(f"Dataset result is missing {path!r}")
        value = value[part]
    return value


def parse_dataset(result: Any, *, items_key: str, columns_key: str) -> Dataset:
    """Validate a declared dataset result exactly; never repair it."""
    raw_rows = _resolve_path(result, items_key)
    raw_columns = _resolve_path(result, columns_key)
    if not isinstance(raw_rows, list):
        raise DatasetContractError(f"Dataset {items_key!r} must be a list of row objects")
    if not isinstance(raw_columns, list):
        raise DatasetContractError(f"Dataset {columns_key!r} must be a list of columns")
    columns: list[DatasetColumn] = []
    for raw_column in raw_columns:
        if not isinstance(raw_column, dict) or "name" not in raw_column or "type_family" not in raw_column:
            raise DatasetContractError("Dataset columns require name and type_family")
        declared = {"name": raw_column["name"], "type_family": raw_column["type_family"]}
        if "currency" in raw_column:
            declared["currency"] = raw_column["currency"]
        try:
            columns.append(DatasetColumn.model_validate(declared))
        except ValidationError as exc:
            raise DatasetContractError(f"Invalid dataset column {raw_column.get('name')!r}: {exc}") from exc
    names = [column.name for column in columns]
    if len(set(names)) != len(names):
        raise DatasetContractError("Dataset column names must be unique")
    declared = set(names)
    numeric = [column.name for column in columns if column.type_family == "numeric"]
    for index, row in enumerate(raw_rows):
        if not isinstance(row, dict):
            raise DatasetContractError(f"Dataset row {index} must be an object")
        undeclared = row.keys() - declared
        if undeclared:
            raise DatasetContractError(f"Dataset row {index} has undeclared columns: {sorted(undeclared)}")
        for name in numeric:
            value = row.get(name)
            if value is not None and not _is_number(value):
                raise DatasetContractError(
                    f"Dataset row {index} numeric column {name!r} holds {_bounded(repr(value))}; "
                    "numeric values must be finite JSON numbers or null"
                )
    return Dataset(rows=raw_rows, columns=columns)


def _bounded(value: Any) -> Any:
    if isinstance(value, str) and len(value) > PROFILE_VALUE_CHARS:
        return value[:PROFILE_VALUE_CHARS] + "…"
    return value


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def partial_period_labels(result: Any, periods: DatasetPeriods) -> list[str]:
    """Period labels the tool reports as partial, validated exactly."""
    partial = _resolve_path(result, periods.partial_periods_key)
    if not isinstance(partial, list) or not all(isinstance(label, str) for label in partial):
        raise DatasetContractError(f"Dataset {periods.partial_periods_key!r} must be a list of period labels")
    return partial


def _date_range(result: Any, start_key: str, end_key: str) -> dict[str, str]:
    start = _resolve_path(result, start_key)
    end = _resolve_path(result, end_key)
    if not isinstance(start, str) or not isinstance(end, str):
        raise DatasetContractError(f"Dataset {start_key!r} and {end_key!r} must be date strings")
    return {"start": start, "end": end}


def period_coverage(result: Any, periods: DatasetPeriods) -> dict[str, Any]:
    """The covered date range (plus requested and available ranges when declared) and partial periods."""
    coverage: dict[str, Any] = {
        "covered_range": _date_range(result, periods.start_key, periods.end_key),
        "partial_periods": partial_period_labels(result, periods),
    }
    if periods.requested_start_key is not None and periods.requested_end_key is not None:
        coverage["requested_range"] = _date_range(result, periods.requested_start_key, periods.requested_end_key)
    if periods.available_start_key is not None and periods.available_end_key is not None:
        coverage["available_range"] = _date_range(result, periods.available_start_key, periods.available_end_key)
    return coverage
