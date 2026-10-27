"""Typed tabular datasets carried by cached tool results.

A cached tool result is view-bindable only when its tool declares a dataset:
the result holds a list of row objects under ``items_key`` and a column schema
under ``columns_key``. Views (charts, tables, metrics) bind to the dataset by
``cr_…`` id, so the rows reach the user without entering model context; the
model sees only ``profile_dataset``'s bounded profile.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import html
import json
import math
import re
from typing import Any, Literal, NamedTuple, get_args

from babel.numbers import list_currencies
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# Must stay in lockstep with the SPA's warehouse/data-view renderers.
ColumnTypeFamily = Literal["numeric", "string", "temporal", "boolean", "variant", "binary"]
COLUMN_TYPE_FAMILIES: frozenset[str] = frozenset(get_args(ColumnTypeFamily))

# ISO 4217 codes (current and historical) from the CLDR data Babel ships.
ISO_4217_CODES: frozenset[str] = frozenset(list_currencies())

PROFILE_SAMPLE_ROWS = 5
PROFILE_DISTINCT_VALUES = 20
PROFILE_VALUE_CHARS = 80
PROFILE_EXTREME_ROWS = 3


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


def _json_number(value: Decimal) -> int | float:
    if not value.is_finite():
        raise DatasetContractError(f"Dataset numeric value {value} is not finite")
    return int(value) if value == value.to_integral_value() else float(value)


def _with_path(result: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    head, _, rest = path.partition(".")
    return {**result, head: _with_path(result[head], rest, value) if rest else value}


def canonical_dataset_result(result: Any, *, items_key: str, columns_key: str) -> Any:
    """The dataset boundary: ``result`` with numeric-column ``Decimal`` values as JSON numbers, validated.

    Database drivers return exact ``Decimal`` for fixed-point columns (money, averages). An integral
    ``Decimal`` becomes an exact ``int``; any other finite one becomes the nearest IEEE-754 double, the
    precision a JSON number keeps in the browser. Every other value in a numeric column must already be a
    finite number or null: a string, bool, NaN or infinity fails the contract instead of being parsed.
    """
    raw_rows = _resolve_path(result, items_key)
    raw_columns = _resolve_path(result, columns_key)
    numeric = (
        {
            column["name"]
            for column in raw_columns
            if isinstance(column, dict) and column.get("type_family") == "numeric"
        }
        if isinstance(raw_columns, list)
        else set()
    )
    if numeric and isinstance(raw_rows, list):
        rows = [
            {
                key: _json_number(value) if key in numeric and isinstance(value, Decimal) else value
                for key, value in row.items()
            }
            if isinstance(row, dict)
            else row
            for row in raw_rows
        ]
        result = _with_path(result, items_key, rows)
    parse_dataset(result, items_key=items_key, columns_key=columns_key)
    return result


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


_SIMPLE_COLUMN_NAME = re.compile(r"[a-z][a-z0-9_]*")


def series_entry(name: str) -> str:
    """One ``series`` entry for a column, escaped to paste unchanged inside a single-quoted attribute.

    Simple snake_case names get a readable label ("total_revenue" → "Total revenue"); any other name is
    already human-authored (a region, a mixed-case header) and is kept as the label.
    """
    label = name.replace("_", " ").capitalize() if _SIMPLE_COLUMN_NAME.fullmatch(name) else name
    entry = json.dumps({"key": name, "label": label}, ensure_ascii=False)
    return html.escape(entry, quote=False).replace("'", "&apos;")


def _extreme_rows(
    column: DatasetColumn, eligible: list[dict[str, Any]], label_columns: list[str], *, highest: bool
) -> list[dict[str, Any]]:
    ranked = sorted(eligible, key=lambda row: row[column.name], reverse=highest)[:PROFILE_EXTREME_ROWS]
    return [{**{key: _bounded(row.get(key)) for key in label_columns}, column.name: row[column.name]} for row in ranked]


def _column_profile(
    column: DatasetColumn, rows: list[dict[str, Any]], label_columns: list[str], extreme_rows: list[dict[str, Any]]
) -> dict[str, Any]:
    values = [row.get(column.name) for row in rows]
    present = [value for value in values if value is not None]
    profile: dict[str, Any] = {
        "name": column.name,
        "type_family": column.type_family,
        "null_count": len(values) - len(present),
    }
    if column.currency is not None:
        profile["currency"] = column.currency
    if column.type_family == "numeric":
        profile["series_entry"] = series_entry(column.name)
        numbers = [value for value in present if _is_number(value)]
        if numbers:
            minimum = min(numbers)
            maximum = max(numbers)
            profile.update(
                {
                    "min": minimum,
                    "max": maximum,
                    "sum": sum(numbers) if all(isinstance(n, int) for n in numbers) else math.fsum(numbers),
                }
            )
            # Peaks and dips are the most narrated statistics; give the model the rows that hold them.
            eligible = [row for row in extreme_rows if _is_number(row.get(column.name))]
            profile["top"] = _extreme_rows(column, eligible, label_columns, highest=True)
            profile["bottom"] = _extreme_rows(column, eligible, label_columns, highest=False)
        return profile
    if column.type_family == "boolean":
        profile["true_count"] = sum(1 for value in present if value is True)
        profile["false_count"] = sum(1 for value in present if value is False)
        return profile
    scalars = [value for value in present if isinstance(value, (str, int, float, bool))]
    distinct = sorted({str(value) for value in scalars})
    profile["distinct_count"] = len(distinct)
    if column.type_family == "temporal" and distinct:
        profile["min"] = distinct[0]
        profile["max"] = distinct[-1]
    elif len(distinct) <= PROFILE_DISTINCT_VALUES:
        profile["distinct_values"] = [_bounded(value) for value in distinct]
    return profile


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


def profile_dataset(dataset: Dataset, *, partial: tuple[str, list[str]] | None = None) -> dict[str, Any]:
    """Bounded model-facing profile: counts, per-column statistics, extremes, time range and samples.

    ``partial`` names the period column and the labels the tool reports as partial; those rows still count
    toward min/max/sum but are left out of each numeric column's ``top``/``bottom`` rows.
    """
    label_columns = [column.name for column in dataset.columns if column.type_family != "numeric"]
    excluded = set(partial[1]) if partial is not None else set()
    extreme_rows = [
        row
        for row in dataset.rows
        if partial is None or not (isinstance(row.get(partial[0]), str) and row[partial[0]] in excluded)
    ]
    columns = [_column_profile(column, dataset.rows, label_columns, extreme_rows) for column in dataset.columns]
    profile: dict[str, Any] = {
        "row_count": len(dataset.rows),
        "columns": columns,
        "sample_rows": [
            {key: _bounded(value) for key, value in row.items()} for row in dataset.rows[:PROFILE_SAMPLE_ROWS]
        ],
    }
    if len(extreme_rows) < len(dataset.rows):
        profile["extremes_note"] = "top/bottom rows exclude the partial_periods"
    temporal = next((column for column in columns if column["type_family"] == "temporal" and "min" in column), None)
    if temporal is not None:
        profile["time_range"] = {"column": temporal["name"], "start": temporal["min"], "end": temporal["max"]}
    return profile


__all__ = [
    "COLUMN_TYPE_FAMILIES",
    "ColumnTypeFamily",
    "Dataset",
    "DatasetColumn",
    "DatasetContractError",
    "ISO_4217_CODES",
    "DatasetPeriods",
    "canonical_dataset_result",
    "partial_period_labels",
    "period_coverage",
    "parse_dataset",
    "profile_dataset",
    "series_entry",
]
