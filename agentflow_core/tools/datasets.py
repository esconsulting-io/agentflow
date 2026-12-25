"""Typed tabular datasets carried by cached tool results.

A cached tool result is view-bindable only when its tool declares a dataset:
the result holds a list of row objects under ``items_key`` and a column schema
under ``columns_key``. Views (charts, tables, metrics) bind to the dataset by
``cr_…`` id, so the rows reach the user without entering model context; the
model sees only ``profile_dataset``'s bounded profile.
"""

from __future__ import annotations

from decimal import Decimal
import html
import json
import math
import re
from typing import Any, get_args

from agentflow_core.datasets import (
    ColumnTypeFamily,
    Dataset,
    DatasetColumn,
    DatasetContractError,
    _bounded,
    _is_number,
    _resolve_path,
    parse_dataset,
)

COLUMN_TYPE_FAMILIES: frozenset[str] = frozenset(get_args(ColumnTypeFamily))

PROFILE_SAMPLE_ROWS = 5
PROFILE_DISTINCT_VALUES = 20
PROFILE_EXTREME_ROWS = 3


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


__all__ = ["COLUMN_TYPE_FAMILIES", "canonical_dataset_result", "parse_dataset", "profile_dataset", "series_entry"]
