"""Value contracts for data-bound A2MDX components."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from pydantic import JsonValue

from agentflow_core.artifacts.a2mdx_bindings import MISSING, lookup_data_path, match_binding, replace_bindings
from agentflow_core.artifacts.a2mdx_contract import COMPONENT_CONTRACT
from agentflow_core.artifacts.a2mdx_diagram import DiagramGraph
from agentflow_core.artifacts.markers import ARTIFACT_ID_PATTERN
from agentflow_core.artifacts.timeline_icons import TIMELINE_ICON_KEYS
from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.datasets import ISO_4217_CODES

MAP_COUNTRY_IDS = frozenset(json.loads(Path(__file__).with_name("map_country_ids.json").read_text()))
_FORMATS = {"text", "number", "currency", "percent"}
TONES: tuple[str, ...] = tuple(COMPONENT_CONTRACT["Text"]["catalog"]["enums"]["tone"])
BUTTON_VARIANTS: tuple[str, ...] = tuple(COMPONENT_CONTRACT["Button"]["catalog"]["enums"]["variant"])
GAPS: tuple[str, ...] = tuple(COMPONENT_CONTRACT["Column"]["catalog"]["enums"]["gap"])
# Row ceiling for model-authored rows and every chart except a ref-bound line chart, whose renderer
# downsamples long series itself; those are bounded only by the result-cache size cap.
CHART_ROW_LIMIT = 2000
# A waterfall draws one lane per step and a beeswarm one mark per row, so each has its own ceiling, the same for
# model-authored rows and ref-bound datasets.
WATERFALL_ROW_LIMIT = 30
BEESWARM_ROW_LIMIT = 6000
BEESWARM_LANE_LIMIT = 20
WATERFALL_NEEDS_ROWS = f"WaterfallChart.rows must contain between 1 and {WATERFALL_ROW_LIMIT} rows, one per step"
WATERFALL_TOTAL_IS_COMPUTED = (
    "WaterfallChart has no total attribute: the final value is always baseline plus the sum of the value_key "
    "column. Remove total and name the final value with total_label."
)


class ViewRowLimitExceeded(ValueError):
    """The shared renderer cannot display this many chart rows."""


# Accepted attributes of each basic-catalog component whose contract declares an attribute allowlist.
COMPONENT_ATTRIBUTES: dict[str, frozenset[str]] = {
    name: frozenset(spec["catalog"]["attributes"]) | spec.get("attributes", {}).keys()
    for name, spec in COMPONENT_CONTRACT.items()
    if "attributes" in spec.get("catalog", {})
}


def resolve_component_value(value: str, data: dict[str, JsonValue]) -> JsonValue:
    def lookup(match: re.Match[str]) -> JsonValue:
        path = match[1].strip()
        value = lookup_data_path(data, path)
        if value is MISSING:
            raise ValueError(f"A2MDX interpolation path is missing data: {path}")
        return value

    whole = match_binding(value)
    if whole:
        return lookup(whole)
    return replace_bindings(lambda match: str(lookup(match)), value)


def _array(value: JsonValue, name: str, *, data_binding: bool = False) -> list[JsonValue]:
    if data_binding and not isinstance(value, list):
        raise ValueError(f"{name} binding must resolve to an array")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} must be a JSON array") from exc
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


def _bound_array(attributes: dict[str, str], key: str, data: dict[str, JsonValue], name: str) -> list[JsonValue]:
    """Resolve an array attribute; a whole data binding must resolve to an array, a literal must be JSON."""
    return _array(
        resolve_component_value(attributes[key], data), name, data_binding=match_binding(attributes[key]) is not None
    )


def _number(value: JsonValue, name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{name} must be a finite number")
    return value


def _is_step_aligned(offset: float, step: float) -> bool:
    steps = offset / step
    return math.isfinite(steps) and math.isclose(steps, round(steps), rel_tol=0, abs_tol=1e-9)


def _validate_slider_range(name: str, minimum: float, maximum: float, step: float) -> None:
    span = maximum - minimum
    if not math.isfinite(span) or span <= 0 or not 0 < step <= span:
        raise ValueError(f"{name} range requires min < max and 0 < step <= max - min")
    if minimum + step == minimum or maximum - step == maximum:
        raise ValueError(f"{name}.step is too small for the range's numeric precision")


def _string(value: JsonValue, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


@dataclass(frozen=True, slots=True)
class FormInput:
    """One declared input, shared by initial-value and submission validation."""

    id: str
    kind: str
    label: str
    initial: JsonValue
    required: bool
    options: dict[str, str] = field(default_factory=dict)
    minimum: int | float | None = None
    maximum: int | float | None = None
    step: int | float | None = None
    max_length: int = 1000

    def validate_value(self, value: JsonValue, *, submitting: bool) -> None:
        name = f"Input {self.id}"
        if self.kind == "checkbox":
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be a boolean")
            if submitting and self.required and not value:
                raise ValueError(f"{name} must be checked")
            return
        if self.kind == "number":
            if value is None and not (submitting and self.required):
                return
            number = _number(value, name)
            if self.minimum is not None and number < self.minimum:
                raise ValueError(f"{name} is below its minimum")
            if self.maximum is not None and number > self.maximum:
                raise ValueError(f"{name} is above its maximum")
            if self.step is not None and not _is_step_aligned(
                number - (self.minimum if self.minimum is not None else 0), self.step
            ):
                raise ValueError(f"{name} must align to its step")
            return
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        if submitting and self.required and not value.strip():
            raise ValueError(f"{name} is required")
        if self.kind in {"text", "textarea"} and len(value) > self.max_length:
            raise ValueError(f"{name} exceeds {self.max_length} characters")
        if self.kind == "select" and value and value not in self.options:
            raise ValueError(f"{name} must match a declared option")


def form_input_definition(attributes: dict[str, str], data: dict[str, JsonValue]) -> FormInput:
    """Compile a bounded declarative input; presentation metadata stays literal."""
    if any("{{" in value for key, value in attributes.items() if key != "initial"):
        raise ValueError("Input metadata must be literal; only initial supports data bindings")
    kind = attributes["type"]
    if kind not in {"text", "textarea", "number", "select", "checkbox"}:
        raise ValueError("Input.type must be text, textarea, number, select, or checkbox")
    if attributes.get("required", "false") not in {"true", "false"}:
        raise ValueError("Input.required must be true or false")
    options: dict[str, str] = {}
    if kind == "select":
        records = _array(attributes.get("options"), "Input.options")
        if not 1 <= len(records) <= 100:
            raise ValueError("Input.options requires between 1 and 100 options")
        for option in records:
            if not isinstance(option, dict) or set(option) != {"value", "label"}:
                raise ValueError("Input.options entries require exactly value and label")
            value = _string(option["value"], "Input option value")
            label = _string(option["label"], "Input option label")
            if value in options:
                raise ValueError("Input option values must be unique")
            options[value] = label
    elif "options" in attributes:
        raise ValueError("Input.options is only supported for select inputs")
    range_values = {
        key: _numeric_attribute(attributes[key], {}, f"Input.{key}")
        for key in ("min", "max", "step")
        if key in attributes
    }
    if range_values and kind != "number":
        raise ValueError("Input min/max/step require a number input")
    if "min" in range_values and "max" in range_values and range_values["min"] > range_values["max"]:
        raise ValueError("Input.min cannot exceed max")
    if "step" in range_values and range_values["step"] <= 0:
        raise ValueError("Input.step must be positive")
    length = attributes.get("max_length", "1000")
    if re.fullmatch(r"[1-9][0-9]*", length) is None or int(length) > 4000:
        raise ValueError("Input.max_length must be an integer from 1 to 4000")
    if "max_length" in attributes and kind not in {"text", "textarea"}:
        raise ValueError("Input.max_length requires a text or textarea input")
    initial: JsonValue = False if kind == "checkbox" else None if kind == "number" else ""
    if "initial" in attributes:
        initial = resolve_component_value(attributes["initial"], data)
        if kind in {"number", "checkbox"} and match_binding(attributes["initial"]) is None:
            try:
                initial = json.loads(attributes["initial"])
            except json.JSONDecodeError as exc:
                raise ValueError("Input numeric/boolean initial must be a JSON literal or data binding") from exc
    field = FormInput(
        id=attributes["id"],
        kind=kind,
        label=_string(attributes["label"], "Input.label"),
        initial=initial,
        required=attributes.get("required", "false") == "true",
        options=options,
        minimum=range_values.get("min"),
        maximum=range_values.get("max"),
        step=range_values.get("step"),
        max_length=int(length),
    )
    field.validate_value(initial, submitting=False)
    return field


def _validate_currency(name: str, format_attribute: str, format_name: str, currency: JsonValue) -> None:
    """A currency format takes exactly one ISO 4217 code; every other format takes no currency."""
    if format_name != "currency":
        if currency is not None:
            raise ValueError(f'{name}.currency is only allowed with {format_attribute}="currency"')
        return
    if currency is None:
        raise ValueError(f'{name} {format_attribute}="currency" requires currency, an ISO 4217 code such as USD')
    if not isinstance(currency, str) or currency not in ISO_4217_CODES:
        raise ValueError(f"{name}.currency {currency!r} is not an ISO 4217 currency code (for example USD, EUR, JPY)")


def _format(format_name: JsonValue, currency: JsonValue, name: str) -> str:
    if not isinstance(format_name, str) or format_name not in _FORMATS:
        raise ValueError(f"{name} format must be text, number, currency, or percent")
    _validate_currency(name, "format", format_name, currency)
    return format_name


def _scalar(value: JsonValue, format_name: str, name: str) -> None:
    if value is None:
        return
    if isinstance(value, (list, dict)):
        raise ValueError(f"{name} must be a scalar or null")
    if format_name != "text" or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        _number(value, name)


def _table_column_contracts(raw_columns: JsonValue) -> list[tuple[str, str]]:
    columns = _array(raw_columns, "Table.columns")
    if not columns or len(columns) > 20:
        raise ValueError("Table.columns must contain between 1 and 20 columns")
    keys: set[str] = set()
    contracts: list[tuple[str, str]] = []
    for column in columns:
        if not isinstance(column, dict) or not {"key", "label"} <= column.keys():
            raise ValueError("Table columns require key and label")
        if set(column) - {"key", "label", "format", "currency"}:
            raise ValueError("Table column contains unsupported fields")
        if "currency" in column and not isinstance(column["currency"], str):
            raise ValueError("Table column currency must be a string")
        key = _string(column["key"], "Table column key")
        _string(column["label"], "Table column label")
        if key in keys:
            raise ValueError("Table column keys must be unique")
        keys.add(key)
        contracts.append((key, _format(column.get("format", "text"), column.get("currency"), "Table column")))
    return contracts


def _validate_table_rows(rows: Sequence[JsonValue], contracts: list[tuple[str, str]], row_key: str | None) -> None:
    ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Table rows must be objects")
        for key, value in row.items():
            _scalar(value, "text", f"Table row {key}")
        if row_key is not None and row_key in row:
            identity = _string(row[row_key], f"Table row {row_key}")
            if identity in ids:
                raise ValueError("Table row identities must be unique")
            ids.add(identity)
        for key, format_name in contracts:
            if key not in row:
                raise ValueError(f"Table row is missing column {key}")
            _scalar(row[key], format_name, f"Table row {key}")


def _validate_table_flags(attributes: dict[str, str]) -> None:
    if attributes.get("sortable", "true") not in {"true", "false"}:
        raise ValueError("Table.sortable must be true or false")
    if attributes.get("searchable", "false") not in {"true", "false"}:
        raise ValueError("Table.searchable must be true or false")


def _validate_table(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _validate_table_flags(attributes)
    if "{{" in attributes.get("row_key", "id"):
        raise ValueError("Table row_key must be literal presentation metadata")
    columns = _bound_array(attributes, "columns", data, "Table.columns")
    contracts = _table_column_contracts(columns)
    rows = _array(resolve_component_value(attributes["rows"], data), "Table.rows")
    if len(rows) > CHART_ROW_LIMIT:
        raise ValueError(f"Table.rows cannot contain more than {CHART_ROW_LIMIT} rows")
    _validate_table_rows(rows, contracts, attributes.get("row_key", "id"))


def validate_table_view(attributes: dict[str, str], rows: Sequence[JsonValue]) -> None:
    """Validate a dataset-bound table with the Table cell and column contracts.

    Dataset rows come from a cached tool result already bounded by the result
    cache, and the table paginates, so the 2,000-row Table ceiling for
    model-authored rows does not apply. ``columns`` defaults to every dataset
    column and ``row_key`` is optional because datasets carry no synthetic ids.
    """
    unknown = set(attributes) - (COMPONENT_ATTRIBUTES["Table"] - {"id", "rows"})
    if unknown:
        raise ValueError(f"Table has unsupported attributes: {', '.join(sorted(unknown))}")
    _validate_table_flags(attributes)
    if "caption" in attributes:
        _string(attributes["caption"], "Table.caption")
    contracts = _table_column_contracts(attributes["columns"]) if "columns" in attributes else []
    _validate_table_rows(rows, contracts, attributes.get("row_key"))


def _numeric_rows(
    value: JsonValue, name: str, *, row_limit: int | None = CHART_ROW_LIMIT
) -> list[tuple[str, int | float]]:
    rows = _array(value, f"{name}.rows")
    if row_limit is not None and len(rows) > row_limit:
        raise ViewRowLimitExceeded(f"{name}.rows cannot contain more than {row_limit} rows")
    validated = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"label", "value"}:
            raise ValueError(f"{name} rows require exactly label and value")
        validated.append((_string(row["label"], f"{name} row label"), _number(row["value"], f"{name} row value")))
    return validated


def _numeric_attribute(raw: str, data: dict[str, JsonValue], name: str) -> float:
    if match_binding(raw):
        value = resolve_component_value(raw, data)
    else:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} must be a finite JSON number or numeric binding") from exc
    return float(_number(value, name))


def _tone(value: JsonValue, name: str) -> None:
    if _string(value, f"{name}.tone") not in TONES:
        raise ValueError(f"{name}.tone must be neutral, positive, warning, critical, or info")


def _validate_timeline(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Timeline.label")
    rows = _bound_array(attributes, "rows", data, "Timeline.rows")
    if len(rows) > 100:
        raise ValueError("Timeline.rows cannot contain more than 100 rows")
    fields = {"id", "title", "date", "description", "status", "tone", "icon"}
    news = attributes.get("id") == "news" and attributes["rows"] == "{{/stories}}"
    if news:
        fields.update({"source", "url", "favicon", "thumbnail", "thumbnail_alt"})
    ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not {"id", "title"} <= row.keys():
            raise ValueError("Timeline rows require id and title")
        if set(row) - fields:
            raise ValueError("Timeline row contains unsupported fields")
        if news:
            for key in ("url", "thumbnail", "favicon"):
                if key in row:
                    _validate_link_href(row[key], f"News {key}")
            if "thumbnail_alt" in row and "thumbnail" not in row:
                raise ValueError("News thumbnail_alt requires thumbnail")
            if "favicon" in row and "source" not in row:
                raise ValueError("News favicon requires source")
        identity = _string(row["id"], "Timeline row id")
        if identity in ids:
            raise ValueError("Timeline row identities must be unique")
        ids.add(identity)
        for key in ("title", "date", "description", "status", "source", "thumbnail_alt"):
            if key in row:
                _string(row[key], f"Timeline row {key}")
        if "icon" in row and _string(row["icon"], "Timeline row icon") not in TIMELINE_ICON_KEYS:
            raise ValueError("Timeline row icon must be a supported timeline icon key")
        if "tone" in row:
            if "status" not in row:
                raise ValueError("Timeline row tone requires status")
            _tone(row["tone"], "Timeline row")


def _validate_saved_map_reference(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if set(attributes) - {"id", "artifact_id"}:
        raise ValueError("Map.artifact_id is disjoint from inline map presentation/data attributes")
    binding = match_binding(attributes["artifact_id"])
    if binding is None:
        raise ValueError("Map.artifact_id must bind a saved map ID from payload data")
    identity = resolve_component_value(attributes["artifact_id"], data)
    if not isinstance(identity, str) or not ARTIFACT_ID_PATTERN.fullmatch(identity):
        raise ValueError("Map.artifact_id must be an exact saved artifact ID")


def _validate_map_regions(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if "region_label" in attributes:
        if "regions" not in attributes:
            raise ValueError("Map.region_label requires regions")
        _string(resolve_component_value(attributes["region_label"], data), "Map.region_label")
    if "regions" not in attributes:
        return
    regions = _bound_array(attributes, "regions", data, "Map.regions")
    if len(regions) > len(MAP_COUNTRY_IDS):
        raise ValueError("Map.regions exceeds supported country coverage")
    countries: set[str] = set()
    for region in regions:
        if not isinstance(region, dict) or region.keys() != {"country", "value"}:
            raise ValueError("Map regions require exactly country and value")
        country = _string(region["country"], "Map region country")
        if country not in MAP_COUNTRY_IDS:
            raise ValueError(f"Map region country is not supported by the bundled outlines: {country}")
        if country in countries:
            raise ValueError("Map region country IDs must be unique")
        countries.add(country)
        if region["value"] is not None:
            _number(region["value"], "Map region value")


def _validate_map_marker_encoding(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if "color_by" in attributes and attributes["color_by"] not in {"category", "value"}:
        raise ValueError("Map.color_by must be category or value")
    for label in ("value_label", "category_label"):
        if label in attributes:
            _string(resolve_component_value(attributes[label], data), f"Map.{label}")
    if "size_by" in attributes and attributes["size_by"] != "value":
        raise ValueError("Map.size_by must be value")
    if "color_by" in attributes and "size_by" in attributes:
        raise ValueError("Map supports color or numeric size, not both")


def _validate_map_marker(
    marker: JsonValue, attributes: dict[str, str], identities: set[str], categories: set[str]
) -> None:
    if not isinstance(marker, dict) or not {"lat", "lng"} <= marker.keys():
        raise ValueError("Map markers require lat and lng")
    if marker.keys() - {"lat", "lng", "label", "id", "details", "category", "value"}:
        raise ValueError("Map marker contains unsupported fields")
    if "category" in marker or attributes.get("color_by") == "category":
        categories.add(_string(marker.get("category"), "Map marker category"))
        if len(categories) > 8:
            raise ValueError("Map supports at most 8 categories")
    if ("value" in marker or "size_by" in attributes or attributes.get("color_by") == "value") and _number(
        marker.get("value"), "Map marker value"
    ) < 0:
        raise ValueError("Map marker value must be nonnegative")
    if "details" in marker:
        details = marker["details"]
        if not isinstance(details, dict) or len(details) > 32:
            raise ValueError("Map marker details must be an object with at most 32 fields")
        if any(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key) is None for key in details):
            raise ValueError("Map marker detail keys must be simple field names")
    latitude = _number(marker["lat"], "Map marker lat")
    longitude = _number(marker["lng"], "Map marker lng")
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise ValueError("Map coordinates require lat between -90 and 90 and lng between -180 and 180")
    if "label" in marker:
        _string(marker["label"], "Map marker label")
    if "id" in marker:
        identity = _string(marker["id"], "Map marker id")
        if identity in identities:
            raise ValueError("Map marker ids must be unique")
        identities.add(identity)


def _validate_map(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if "artifact_id" in attributes:
        _validate_saved_map_reference(attributes, data)
        return
    if attributes.get("basemap", "overview") not in {"overview", "light", "streets"}:
        raise ValueError("Map.basemap must be overview, light, or streets")
    if "title" in attributes:
        _string(resolve_component_value(attributes["title"], data), "Map.title")
    _validate_map_regions(attributes, data)
    markers = _bound_array(attributes, "markers", data, "Map.markers")
    if len(markers) > 200:
        raise ValueError("Map.markers cannot contain more than 200 locations")
    _validate_map_marker_encoding(attributes, data)
    identities: set[str] = set()
    categories: set[str] = set()
    for marker in markers:
        _validate_map_marker(marker, attributes, identities, categories)


def _validate_calendar(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Calendar.label")
    if attributes.get("view", "month") not in {"month", "week", "day", "agenda"}:
        raise ValueError("Calendar.view must be month, week, day, or agenda")
    if "date" in attributes:
        _calendar_date(resolve_component_value(attributes["date"], data))
    rows = _bound_array(attributes, "rows", data, "Calendar.rows")
    if len(rows) > 200:
        raise ValueError("Calendar.rows cannot contain more than 200 events")
    identities: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not {"id", "title", "start", "end"} <= row.keys():
            raise ValueError("Calendar events require id, title, start, and end")
        if row.keys() - {"id", "title", "start", "end", "all_day", "description", "location"}:
            raise ValueError("Calendar event contains unsupported fields")
        identity = _string(row["id"], "Calendar event id")
        if identity in identities:
            raise ValueError("Calendar event identities must be unique")
        identities.add(identity)
        _string(row["title"], "Calendar event title")
        for key in ("description", "location"):
            if key in row:
                _string(row[key], f"Calendar event {key}")
        all_day = row.get("all_day", False)
        if not isinstance(all_day, bool):
            raise ValueError("Calendar event all_day must be a boolean")
        if all_day:
            start, end = (_calendar_date(row[key]) for key in ("start", "end"))
        else:
            start, end = (_calendar_timestamp(row[key]) for key in ("start", "end"))
        if end <= start:
            raise ValueError("Calendar event end must be after start; all-day end is exclusive")


def _calendar_date(value: JsonValue) -> date:
    if not isinstance(value, str) or re.fullmatch(r"[1-9]\d{3}-\d{2}-\d{2}", value) is None:
        raise ValueError("Calendar date must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Calendar date must be a valid calendar date") from exc


def _calendar_timestamp(value: JsonValue) -> datetime:
    if (
        not isinstance(value, str)
        or re.fullmatch(
            r"[1-9]\d{3}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-](?:0\d|1[0-3]):[0-5]\d|[+-]14:00)",
            value,
        )
        is None
    ):
        raise ValueError("Calendar timed events require ISO timestamps with explicit timezone offsets")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Calendar timed events require valid ISO timestamps") from exc


def _validate_kanban(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Kanban.label")
    if "{{" in attributes["columns"]:
        raise ValueError("Kanban.columns must be literal JSON")
    columns = _array(attributes["columns"], "Kanban.columns")
    if not 1 <= len(columns) <= 8:
        raise ValueError("Kanban.columns requires between 1 and 8 columns")
    column_ids: set[str] = set()
    for column in columns:
        if not isinstance(column, dict) or set(column) != {"id", "title"}:
            raise ValueError("Kanban columns require exactly id and title")
        identity = _string(column["id"], "Kanban column id")
        _string(column["title"], "Kanban column title")
        if identity in column_ids:
            raise ValueError("Kanban column identities must be unique")
        column_ids.add(identity)
    rows = _bound_array(attributes, "rows", data, "Kanban.rows")
    if len(rows) > 200:
        raise ValueError("Kanban.rows cannot contain more than 200 cards")
    ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not {"id", "title", "column"} <= row.keys():
            raise ValueError("Kanban cards require id, title, and column")
        if set(row) - {"id", "title", "column", "description", "owner", "priority", "due"}:
            raise ValueError("Kanban card contains unsupported fields")
        for key, value in row.items():
            _string(value, f"Kanban card {key}")
        identity = _string(row["id"], "Kanban card id")
        if identity in ids:
            raise ValueError("Kanban card identities must be unique")
        ids.add(identity)
        if _string(row["column"], "Kanban card column") not in column_ids:
            raise ValueError("Kanban card column must match a declared column")


def _record_rows(value: JsonValue, name: str, *, row_limit: int | None = CHART_ROW_LIMIT) -> list[dict[str, JsonValue]]:
    rows = _array(value, f"{name}.rows")
    if row_limit is not None and len(rows) > row_limit:
        raise ViewRowLimitExceeded(f"{name}.rows cannot contain more than {row_limit} rows")
    records: list[dict[str, JsonValue]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{name}.rows must contain objects")
        records.append(row)
    return records


def _field(attributes: dict[str, str], name: str) -> str:
    field = _string(attributes.get("field"), f"{name}.field")
    if "{{" in field:
        raise ValueError(f"{name}.field must be literal metadata")
    return field


def _validate_filter(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Filter.label")
    binding = match_binding(attributes["rows"])
    if binding is None or not binding[1].strip().startswith("/"):
        raise ValueError("Filter.rows must be a whole data binding")
    kind = attributes["kind"]
    if kind not in {"select", "search", "checkbox", "minimum"}:
        raise ValueError("Filter.kind must be select, search, checkbox, or minimum")
    field = _field(attributes, "Filter")
    for row in _record_rows(resolve_component_value(attributes["rows"], data), "Filter"):
        if field not in row:
            raise ValueError(f"Filter row is missing field {field}")
        value = row[field]
        if kind in {"select", "search"}:
            if not isinstance(value, str):
                raise ValueError(f"Filter {kind} field must contain strings")
        elif kind == "checkbox":
            if not isinstance(value, bool):
                raise ValueError("Filter checkbox field must contain booleans")
        else:
            _number(value, "Filter minimum field")
    if kind == "minimum":
        if not {"min", "max", "step"} <= attributes.keys():
            raise ValueError("Filter minimum requires min, max, and step")
        minimum, maximum, step = (
            _numeric_attribute(attributes[key], data, f"Filter.{key}") for key in ("min", "max", "step")
        )
        _validate_slider_range("Filter", minimum, maximum, step)
        if not _is_step_aligned(maximum - minimum, step):
            raise ValueError("Filter.max must align to step from min")
    elif {"min", "max", "step"} & attributes.keys():
        raise ValueError("Filter range attributes require kind=minimum")


def _validate_metric_aggregate(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if "value" in attributes:
        raise ValueError("Metric must use either value or rows/aggregate")
    operation = attributes.get("aggregate")
    if operation not in {"count", "sum", "average", "min", "max"}:
        raise ValueError("Metric.aggregate must be count, sum, average, min, or max")
    rows = _record_rows(resolve_component_value(attributes["rows"], data), "Metric")
    if operation == "count":
        if "field" in attributes:
            raise ValueError("Metric count does not accept field")
        return
    field = _field(attributes, "Metric")
    total_magnitude = 0.0
    for row in rows:
        if field not in row:
            raise ValueError(f"Metric row is missing field {field}")
        total_magnitude += abs(_number(row[field], "Metric aggregate field"))
    if not math.isfinite(total_magnitude):
        raise ValueError("Metric aggregate magnitude must remain finite")


def _validate_value_format(name: str, attributes: dict[str, str]) -> None:
    """Charts share one value format: number, percent (ratios) or currency with an ISO 4217 code."""
    value_format = attributes.get("value_format", "number")
    if value_format not in {"number", "percent", "currency"}:
        raise ValueError(f"{name}.value_format must be number, percent, or currency")
    _validate_currency(name, "value_format", value_format, attributes.get("currency"))


_BAND_LEVEL = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%")


@dataclass(frozen=True, slots=True)
class _Band:
    series: str
    lower: str
    upper: str
    level: float


def _forecast_bands(
    name: str, attributes: dict[str, str], roles: dict[str, str], keys: set[str], label_key: str
) -> list[_Band]:
    """Parse ``bands``: prediction intervals around a forecast series on a line chart."""
    if "bands" not in attributes:
        return []
    if name != "LineChart":
        raise ValueError(f"{name} does not support bands; bands are a line_chart option")
    if "{{" in attributes["bands"]:
        raise ValueError("LineChart.bands must be literal presentation metadata")
    raw = _array(attributes["bands"], "LineChart.bands")
    if not 1 <= len(raw) <= 3:
        raise ValueError("LineChart.bands must contain between 1 and 3 bands")
    bands: list[_Band] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"for", "lower", "upper", "label"}:
            raise ValueError("LineChart bands require exactly for, lower, upper and label")
        series = _string(item["for"], "LineChart band for")
        if roles.get(series) != "forecast":
            raise ValueError(f'LineChart band for {series!r} must name a series whose role is "forecast"')
        lower = _string(item["lower"], "LineChart band lower")
        upper = _string(item["upper"], "LineChart band upper")
        if lower == upper or {lower, upper} & (keys | {label_key}):
            raise ValueError("LineChart band lower and upper must be distinct columns, not series or label_key")
        level = _BAND_LEVEL.search(_string(item["label"], "LineChart band label"))
        if level is None:
            raise ValueError('LineChart band label must state its interval level, for example "80% interval"')
        bands.append(_Band(series, lower, upper, float(level.group(1))))
    return bands


def _validate_forecast_rows(
    name: str, bands: list[_Band], roles: dict[str, str], rows: list[dict[str, JsonValue]]
) -> None:
    actuals = [key for key, role in roles.items() if role == "actual"]
    if len(actuals) > 1:
        raise ValueError(f"{name} can have only one actual series")
    # A forecast line must connect even when it has no interval bands. The
    # browser applies this contract to every series with role="forecast".
    by_series: dict[str, list[_Band]] = {key: [] for key, role in roles.items() if role == "forecast"}
    for band in bands:
        by_series.setdefault(band.series, []).append(band)
    for series, series_bands in by_series.items():
        ordered = sorted(series_bands, key=lambda band: band.level)
        if len({band.level for band in ordered}) != len(ordered):
            raise ValueError(f"{name} bands for {series!r} must have distinct interval levels")
        for index, row in enumerate(rows):
            forecast = row.get(series)
            previous: tuple[float, float] | None = None
            for band in ordered:
                lower, upper = row.get(band.lower), row.get(band.upper)
                if forecast is None:
                    if lower is not None or upper is not None:
                        raise ValueError(f"{name} band {band.lower}/{band.upper} must be null where {series} is null")
                    continue
                low = _number(lower, f"{name} band {band.lower}")
                high = _number(upper, f"{name} band {band.upper}")
                value = _number(forecast, f"{name} series {series}")
                if not low <= value <= high:
                    raise ValueError(f"{name} row {index}: needs {band.lower} <= {series} <= {band.upper}")
                if previous is not None and not (low <= previous[0] and previous[1] <= high):
                    raise ValueError(f"{name} row {index}: the {band.level:g}% band must contain the narrower band")
                previous = (low, high)
        for actual in actuals:
            last_actual = max((i for i, row in enumerate(rows) if row.get(actual) is not None), default=None)
            first_forecast = min((i for i, row in enumerate(rows) if row.get(series) is not None), default=None)
            if first_forecast is None:
                continue
            if (
                last_actual is None
                or first_forecast != last_actual
                or rows[last_actual][actual] != rows[last_actual][series]
            ):
                raise ValueError(
                    f"{name} forecast {series!r} must start at the last {actual!r} row with an equal value, so "
                    "the actual and forecast lines connect"
                )


@dataclass(frozen=True, slots=True)
class _Members:
    series: str
    keys: tuple[str, ...]


def _line_members(
    name: str, attributes: dict[str, str], keys: set[str], label_key: str, bands: list[_Band]
) -> list[_Members]:
    """Parse ``members``: individual lines behind a series on a line chart, hidden until the viewer shows them."""
    if "members" not in attributes:
        return []
    if name != "LineChart":
        raise ValueError(f"{name} does not support members; members are a line_chart option")
    if "{{" in attributes["members"]:
        raise ValueError("LineChart.members must be literal presentation metadata")
    if "group_key" in attributes:
        raise ValueError("LineChart.members cannot be combined with group_key")
    raw = _array(attributes["members"], "LineChart.members")
    if not 1 <= len(raw) <= 2:
        raise ValueError("LineChart.members must contain 1 or 2 entries")
    reserved = keys | {label_key} | {column for band in bands for column in (band.lower, band.upper)}
    members: list[_Members] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"for", "keys", "label"}:
            raise ValueError("LineChart members require exactly for, keys and label")
        series = _string(item["for"], "LineChart members for")
        if series not in keys:
            raise ValueError(f"LineChart members for {series!r} must name a declared series key")
        if any(entry.series == series for entry in members):
            raise ValueError(f"LineChart members name the series {series!r} more than once")
        columns = item["keys"]
        if not isinstance(columns, list) or not 2 <= len(columns) <= 100:
            raise ValueError("LineChart members keys must be an array of 2 to 100 column names")
        names = [_string(column, "LineChart members key") for column in columns]
        if len(set(names)) != len(names):
            raise ValueError("LineChart members keys must be distinct")
        taken = sorted(set(names) & reserved)
        if taken:
            raise ValueError(
                f"LineChart members keys must be their own columns, not a series key, label_key, band column or "
                f"another members entry's column: {', '.join(taken)}"
            )
        label = item["label"]
        if not isinstance(label, str) or not label.strip() or len(label) > 40:
            raise ValueError("LineChart members label must be a nonempty string of at most 40 characters")
        reserved |= set(names)
        members.append(_Members(series, tuple(names)))
    return members


def _validate_member_rows(name: str, members: list[_Members], rows: list[dict[str, JsonValue]]) -> None:
    for row in rows:
        for entry in members:
            for key in entry.keys:
                if key not in row:
                    raise ValueError(f"{name} row is missing members column {key}")
                if row[key] is not None:
                    _number(row[key], f"{name} members column {key}")


_ANNOTATION_SHAPES = {
    "event": ({"type", "at", "label"}, {"detail"}),
    "range": ({"type", "from", "to", "label"}, {"detail"}),
    "target": ({"type", "value", "label"}, set()),
}
_ANNOTATION_SHAPE_TEXT = (
    '{"type":"event","at":<label value>,"label":<1-40 chars>,"detail"?:<=160 chars}, '
    '{"type":"range","from":<label value>,"to":<label value>,"label":<1-40 chars>,"detail"?:<=160 chars}, or '
    '{"type":"target","value":<number>,"label":<1-40 chars>}'
)
_MONTH = re.compile(r"^\d{4}-\d{2}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _axis_moment(value: JsonValue) -> datetime | None:
    """Timestamp of a temporal axis label: an ISO date or date-time, or a YYYY-MM month."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(f"{value}-01" if _MONTH.match(value) else value)
    except ValueError:
        return None


def _annotation_text(value: JsonValue, field: str, limit: int) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or _CONTROL_CHARS.search(value):
        raise ValueError(f"Chart annotation {field} must be plain text of 1-{limit} characters")


def _validate_annotations(
    name: str, raw: str, rows: list[dict[str, JsonValue]], label_key: str, value_keys: set[str]
) -> None:
    """Events, ranges and targets drawn over a line or bar chart, checked against the chart's own data."""
    if "{{" in raw:
        raise ValueError(f"{name}.annotations must be literal presentation metadata")
    annotations = _array(raw, f"{name}.annotations")
    if len(annotations) > 12:
        raise ValueError(f"{name}.annotations can contain at most 12 annotations")
    labels = [row.get(label_key) for row in rows if label_key in row]
    moments = [_axis_moment(label) for label in labels]
    temporal = bool(labels) and all(moment is not None for moment in moments)
    # A time axis is either all UTC-offset date-times or all local (naive) dates and times: the two cannot be
    # ordered against each other, so a mixed axis, or an annotation in the other form, is an authoring error.
    axis_has_offset = temporal and moments[0] is not None and moments[0].tzinfo is not None
    if temporal and any((moment is not None and moment.tzinfo is not None) != axis_has_offset for moment in moments):
        raise ValueError(
            f"{label_key} mixes date-times with and without a UTC offset; annotations need one form for every label"
        )
    order = {label: index for index, label in reversed(list(enumerate(labels))) if isinstance(label, str)}
    values = [
        float(value)
        for row in rows
        for key in value_keys
        if isinstance(value := row.get(key), (int, float)) and not isinstance(value, bool)
    ]

    def position(point: JsonValue, field: str) -> float:
        if temporal:
            moment = _axis_moment(point)
            known = [m for m in moments if m is not None]
            if moment is None:
                raise ValueError(f"Chart annotation {field} {point!r} is not a date on this time axis")
            if (moment.tzinfo is not None) != axis_has_offset:
                raise ValueError(
                    f"Chart annotation {field} {point!r} "
                    + (
                        f"needs a UTC offset like the {label_key} labels"
                        if axis_has_offset
                        else f"must not carry a UTC offset; the {label_key} labels have none"
                    )
                )
            if not min(known) <= moment <= max(known):
                raise ValueError(
                    f"Chart annotation {field} {point!r} is outside the data's range "
                    f"{labels[moments.index(min(known))]}..{labels[moments.index(max(known))]}"
                )
            return (moment - min(known)).total_seconds()
        if not isinstance(point, str) or point not in order:
            raise ValueError(f"Chart annotation {field} {point!r} must equal an existing {label_key} value")
        return float(order[point])

    for item in annotations:
        if not isinstance(item, dict):
            raise ValueError(f"Chart annotations must be one of: {_ANNOTATION_SHAPE_TEXT}")
        annotation: dict[str, JsonValue] = item
        kind = annotation.get("type")
        shape = _ANNOTATION_SHAPES.get(kind) if isinstance(kind, str) else None
        if shape is None or not shape[0] <= set(annotation) <= shape[0] | shape[1]:
            raise ValueError(f"Chart annotations must be one of: {_ANNOTATION_SHAPE_TEXT}")
        _annotation_text(annotation["label"], "label", 40)
        if "detail" in annotation:
            _annotation_text(annotation["detail"], "detail", 160)
        if kind == "event":
            position(annotation["at"], "at")
        elif kind == "range":
            if position(annotation["from"], "from") >= position(annotation["to"], "to"):
                raise ValueError("Chart annotation range needs from before to")
        else:
            target = _number(annotation["value"], "Chart annotation target value")
            if values:
                low, high = min(values), max(values)
                margin = 0.5 * (high - low) if high > low else 0.5 * max(abs(high), 1.0)
                if not low - margin <= target <= high + margin:
                    raise ValueError(
                        f"Chart annotation target {target:g} is far outside the data ({low:g} to {high:g}); "
                        "a target must lie within the data's range extended by half of it (by half the value, "
                        "at least 0.5, when every value is equal)"
                    )


def _chart_series_keys(name: str, series: list[JsonValue], label_key: str) -> tuple[set[str], dict[str, str]]:
    """Validate the literal ``series`` entries; return their value keys and each declared line role."""
    keys: set[str] = set()
    labels: set[str] = set()
    roles: dict[str, str] = {}
    for item in series:
        allowed_keys = {"key", "label", "role", "dash_length"} if name == "LineChart" else {"key", "label"}
        if not isinstance(item, dict) or not {"key", "label"} <= set(item) <= allowed_keys:
            raise ValueError(
                f"{name} series require exactly key and label"
                + (" (plus an optional role or dash_length)" if name == "LineChart" else "")
            )
        key = _string(item["key"], f"{name} series key")
        if "role" in item:
            role = item["role"]
            if not isinstance(role, str) or role not in {"actual", "forecast"}:
                raise ValueError(f'{name} series role must be "actual" or "forecast"')
            roles[key] = role
        if "dash_length" in item:
            if "role" in item:
                raise ValueError(f"{name} series with a role cannot set dash_length")
            dash_length = _number(item["dash_length"], f"{name} series dash_length")
            if dash_length < 0:
                raise ValueError(f"{name} series dash_length must be nonnegative")
        label = _string(item["label"], f"{name} series label")
        if key == label_key or key in keys or label in labels:
            raise ValueError(f"{name} series keys and labels must be unique and separate from label_key")
        keys.add(key)
        labels.add(label)
    return keys, roles


def _validate_series_field_keys(
    name: str,
    series: list[JsonValue],
    keys: set[str],
    roles: dict[str, str],
    label_key: str,
    *,
    group_key: str | None,
    size_key: str | None,
) -> None:
    for field_name, field_key in (("group_key", group_key), ("size_key", size_key)):
        if field_key is not None:
            _string(field_key, f"{name} {field_name}")
            if "{{" in field_key or field_key in keys or field_key == label_key:
                raise ValueError(
                    f"{name} field keys must be literal and distinct: {field_name} {field_key!r} must differ "
                    "from label_key and every series key"
                )
    grouped_forecast = name == "LineChart" and len(series) == 2 and sorted(roles.values()) == ["actual", "forecast"]
    if group_key is not None and len(series) != 1 and not grouped_forecast:
        raise ValueError(
            f"{name}.group_key requires exactly one value series"
            + (' (or, for a forecast, exactly two with roles "actual" and "forecast")' if name == "LineChart" else "")
        )
    if group_key is not None and group_key == size_key:
        raise ValueError(f"{name} group_key and size_key must be distinct")


def _validate_grouped_forecast_rows(
    name: str,
    bands: list[_Band],
    roles: dict[str, str],
    records: list[dict[str, JsonValue]],
    *,
    label_key: str,
    group_key: str,
) -> None:
    # The renderer aligns every group to one first-seen label axis.
    per_group: dict[str, list[dict[str, JsonValue]]] = {}
    label_positions: dict[str, int] = {}
    for record in records:
        label = _string(record.get(label_key), f"{name} row label")
        label_positions.setdefault(label, len(label_positions))
        per_group.setdefault(_string(record.get(group_key), f"{name} group value"), []).append(record)
    for group_records in per_group.values():
        axis_rows = sorted(
            group_records, key=lambda row: label_positions[_string(row.get(label_key), f"{name} row label")]
        )
        _validate_forecast_rows(name, bands, roles, axis_rows)


def _validate_series_row(
    name: str,
    row: dict[str, JsonValue],
    attributes: dict[str, str],
    keys: set[str],
    *,
    label_key: str,
    group_key: str | None,
    size_key: str | None,
    groups: set[str],
    seen_labels: set[tuple[str | None, str]],
    null_series_gaps: bool,
) -> None:
    group: str | None = None
    if group_key is not None:
        group = _string(row.get(group_key), f"{name} group value")
        groups.add(group)
        if len(groups) > 8:
            raise ValueError(f"{name} cannot contain more than 8 groups")
    if size_key is not None and _number(row.get(size_key), f"{name} bubble size") <= 0:
        raise ValueError(f"{name} bubble size must be positive")
    if label_key not in row:
        raise ValueError(f"{name} row is missing label_key {label_key}")
    if name in {"ScatterChart", "BubbleChart"}:
        x = _number(row[label_key], f"{name} x value")
        if attributes.get("x_scale") == "log" and x <= 0:
            raise ValueError(f"{name} logarithmic x values must be positive")
    else:
        label = _string(row[label_key], f"{name} row label")
        if name in {"LineChart", "BarChart"}:
            identity = (group, label)
            if identity in seen_labels:
                if group_key is None:
                    raise ValueError(
                        f"{name} has repeated {label_key} value {label!r}. Long-format rows need "
                        "group_key naming the column that splits them into series (at most 8 groups, one "
                        "series)."
                    )
                raise ValueError(f"{name} repeats {label_key} value {label!r} within group {group!r}")
            seen_labels.add(identity)
    for key in keys:
        if key not in row:
            raise ValueError(f"{name} row is missing series {key}")
        if row[key] is None and null_series_gaps:
            continue
        y = _number(row[key], f"{name} series {key}")
        if attributes.get("y_scale") == "log" and y <= 0:
            raise ValueError(f"{name} logarithmic y values must be positive")


def _validate_scatter_markers(attributes: dict[str, str], targets: set[str]) -> None:
    if attributes.get("auto_markers", "false") not in {"true", "false"}:
        raise ValueError("ScatterChart.auto_markers must be true or false")
    if "markers" not in attributes:
        return
    markers = _array(attributes["markers"], "ScatterChart.markers")
    if not markers:
        raise ValueError("ScatterChart.markers must contain at least one override")
    shapes = ("circle", "diamond", "square", "triangle", "plus", "cross", "line", "star", "sparkle")
    seen: set[str] = set()
    for marker in markers:
        if not isinstance(marker, dict) or marker.keys() != {"key", "shape"}:
            raise ValueError("ScatterChart.markers entries require exactly key and shape")
        key = _string(marker["key"], "ScatterChart marker key")
        if key not in targets or key in seen:
            raise ValueError("ScatterChart marker keys must be unique and match a group value or ungrouped series key")
        if marker["shape"] not in shapes:
            raise ValueError(f"ScatterChart marker shape must be one of {', '.join(shapes)}")
        seen.add(key)


def _validate_chart_series(
    name: str,
    attributes: dict[str, str],
    data: dict[str, JsonValue],
    *,
    null_series_gaps: bool,
    row_limit: int | None,
) -> None:
    if "{{" in attributes["series"] or "{{" in attributes.get("label_key", "label"):
        raise ValueError(f"{name} series and label_key must be literal presentation metadata")
    series = _array(attributes["series"], f"{name}.series")
    if not 1 <= len(series) <= 8:
        raise ValueError(f"{name}.series must contain between 1 and 8 series")
    label_key = _string(attributes.get("label_key", "label"), f"{name}.label_key")
    keys, roles = _chart_series_keys(name, series, label_key)
    _validate_value_format(name, attributes)
    for axis in ("x", "y"):
        if attributes.get(f"{axis}_scale", "linear") not in {"linear", "log"}:
            raise ValueError(f"{name}.{axis}_scale must be linear or log")
    if attributes.get("show_values", "false") not in {"true", "false"}:
        raise ValueError(f"{name}.show_values must be true or false")
    group_key = attributes.get("group_key")
    size_key = attributes.get("size_key")
    _validate_series_field_keys(name, series, keys, roles, label_key, group_key=group_key, size_key=size_key)
    groups: set[str] = set()
    # Line and bar charts draw one point per label (per group with group_key), so a repeated
    # label would silently zigzag one series; reject it and point at group_key.
    seen_labels: set[tuple[str | None, str]] = set()
    bands = _forecast_bands(name, attributes, roles, keys, label_key)
    members = _line_members(name, attributes, keys, label_key, bands)
    if (bands or members) and row_limit is None:
        # Bands and members are drawn point by point; the density (downsampled) view never applies to them.
        row_limit = CHART_ROW_LIMIT
    records = _record_rows(resolve_component_value(attributes["rows"], data), name, row_limit=row_limit)
    _validate_member_rows(name, members, records)
    if name == "LineChart" and (roles or bands):
        if group_key is None:
            _validate_forecast_rows(name, bands, roles, records)
        else:
            _validate_grouped_forecast_rows(name, bands, roles, records, label_key=label_key, group_key=group_key)
    for row in records:
        _validate_series_row(
            name,
            row,
            attributes,
            keys,
            label_key=label_key,
            group_key=group_key,
            size_key=size_key,
            groups=groups,
            seen_labels=seen_labels,
            null_series_gaps=null_series_gaps,
        )
    if name == "ScatterChart":
        _validate_scatter_markers(attributes, groups if group_key is not None else keys)
    # After the row contracts, so every label and series value the annotations are checked against is valid.
    if "annotations" in attributes:
        _validate_annotations(name, attributes["annotations"], records, label_key, keys)


def _column_keys(name: str, attributes: dict[str, str], key_attributes: tuple[str, ...]) -> dict[str, str]:
    """Read the literal column-name attributes a chart declares; each must name a different column."""
    keys: dict[str, str] = {}
    for attribute in key_attributes:
        if attribute not in attributes:
            continue
        key = _string(attributes[attribute], f"{name}.{attribute}")
        if "{{" in key:
            raise ValueError(f"{name}.{attribute} must be a literal column name")
        keys[attribute] = key
    if len(set(keys.values())) != len(keys):
        raise ValueError(f"{name} {', '.join(keys)} must name different columns")
    return keys


def _validate_chart_text(name: str, attributes: dict[str, str], attribute: str, *, minimum: int, limit: int) -> None:
    if attribute not in attributes:
        return
    value = attributes[attribute]
    if "{{" in value:
        raise ValueError(f"{name}.{attribute} must be literal text")
    if not minimum <= len(value) <= limit:
        raise ValueError(
            f"{name}.{attribute} must be {minimum} to {limit} characters"
            if minimum
            else f"{name}.{attribute} must be at most {limit} characters"
        )


def _validate_cell_text(value: JsonValue, name: str, limit: int) -> None:
    if value is not None and (not isinstance(value, str) or len(value) > limit):
        raise ValueError(f"{name} must be a string of at most {limit} characters or null")


def _validate_waterfall(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    """How a starting value becomes a final value through signed steps; the final value is computed."""
    name = "WaterfallChart"
    keys = _column_keys(name, attributes, ("label_key", "value_key", "detail_key"))
    label_key, value_key, detail_key = keys["label_key"], keys["value_key"], keys.get("detail_key")
    try:
        baseline = json.loads(attributes["baseline"])
    except json.JSONDecodeError as exc:
        raise ValueError(f'{name}.baseline must be a literal finite number, for example baseline="120.5"') from exc
    running: int | float = _number(baseline, f"{name}.baseline")
    for attribute, minimum in (("baseline_label", 1), ("total_label", 1), ("baseline_note", 0), ("total_note", 0)):
        _validate_chart_text(name, attributes, attribute, minimum=minimum, limit=40)
    _validate_value_format(name, attributes)
    rows = _record_rows(resolve_component_value(attributes["rows"], data), name, row_limit=WATERFALL_ROW_LIMIT)
    if not rows:
        raise ValueError(WATERFALL_NEEDS_ROWS)
    labels: set[str] = set()
    # Bottom row to top row, the order the bars accumulate in, so every running total drawn is checked.
    for row in reversed(rows):
        if label_key not in row:
            raise ValueError(f"{name} row is missing label_key {label_key}")
        label = _string(row[label_key], f"{name} row label")
        if label in labels:
            raise ValueError(f"{name} repeats {label_key} value {label!r}; every step needs its own name")
        labels.add(label)
        if value_key not in row:
            raise ValueError(f"{name} row is missing value_key {value_key}")
        step = _number(row[value_key], f"{name} step {value_key}")
        try:
            running += step
            finite = math.isfinite(running)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError(f"{name} baseline plus its steps must remain a finite number")
        if detail_key is not None:
            _validate_cell_text(row.get(detail_key), f"{name} row {detail_key}", 40)


def _validate_beeswarm(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    """How one value is distributed across many points, one lane per label, with an optional color scale."""
    name = "BeeswarmChart"
    keys = _column_keys(name, attributes, ("label_key", "value_key", "color_key", "detail_key"))
    label_key, value_key = keys["label_key"], keys["value_key"]
    color_key, detail_key = keys.get("color_key"), keys.get("detail_key")
    scale_ends = {"color_low_label", "color_high_label"}
    if color_key is None:
        stray = sorted((scale_ends | {"color_label"}) & attributes.keys())
        if stray:
            raise ValueError(f"{name} {', '.join(stray)} require color_key, the column that colors the points")
    else:
        missing = sorted(scale_ends - attributes.keys())
        if missing:
            raise ValueError(
                f"{name}.color_key requires {', '.join(missing)}, the names of the two ends of the color scale"
            )
    for attribute, minimum, limit in (
        ("color_low_label", 1, 20),
        ("color_high_label", 1, 20),
        ("color_label", 0, 40),
        ("x_label", 0, 60),
    ):
        _validate_chart_text(name, attributes, attribute, minimum=minimum, limit=limit)
    _validate_value_format(name, attributes)
    rows = _record_rows(resolve_component_value(attributes["rows"], data), name, row_limit=BEESWARM_ROW_LIMIT)
    lanes: set[str] = set()
    for row in rows:
        if label_key not in row:
            raise ValueError(f"{name} row is missing label_key {label_key}")
        lanes.add(_string(row[label_key], f"{name} row label"))
        if len(lanes) > BEESWARM_LANE_LIMIT:
            raise ValueError(f"{name} cannot contain more than {BEESWARM_LANE_LIMIT} distinct {label_key} values")
        if value_key not in row:
            raise ValueError(f"{name} row is missing value_key {value_key}")
        _number(row[value_key], f"{name} point {value_key}")
        if color_key is not None:
            color = row.get(color_key)
            if color is not None and (
                isinstance(color, bool) or not isinstance(color, (int, float)) or not 0 <= color <= 1
            ):
                raise ValueError(f"{name} {color_key} values must be numbers from 0 to 1, or null")
        if detail_key is not None:
            _validate_cell_text(row.get(detail_key), f"{name} row {detail_key}", 80)


def _validate_video_captions(value: JsonValue) -> None:
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("Video.captions must be an array of at most 8 tracks")
    files: set[str] = set()
    labels: set[str] = set()
    defaults = 0
    for track in value:
        if (
            not isinstance(track, dict)
            or not {"file_id", "language", "label"} <= track.keys()
            or track.keys() - {"file_id", "language", "label", "default"}
        ):
            raise ValueError("Video caption tracks require file_id, language, label, and optional default only")
        file_id = validate_attachment_file_id(_string(track["file_id"], "Video caption file_id"))
        label = _string(track["label"], "Video caption label")
        language = _string(track["language"], "Video caption language")
        if not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", language):
            raise ValueError(
                "Video caption language must use a 2-3 letter language code with optional hyphenated subtags"
            )
        default = track.get("default", False)
        if not isinstance(default, bool):
            raise ValueError("Video caption default must be a boolean")
        defaults += default
        if file_id in files or label in labels:
            raise ValueError("Video caption file IDs and labels must be unique")
        files.add(file_id)
        labels.add(label)
    if defaults > 1:
        raise ValueError("Video captions may have at most one default track")


def _validate_attachment_binding(name: str, binding: str, data: dict[str, JsonValue]) -> None:
    if not match_binding(binding):
        raise ValueError(f"{name}.file must bind an attachment object from example_data")
    value = resolve_component_value(binding, data)
    if not isinstance(value, dict) or set(value) != {"file_id"}:
        raise ValueError(f"{name}.file must contain exactly file_id")
    validate_attachment_file_id(_string(value["file_id"], f"{name}.file.file_id"))


def _validate_link_href(value: JsonValue, name: str) -> None:
    href = _string(value, f"{name}.href")
    if "\\" in href or re.search(r"[\x00-\x20]", href):
        raise ValueError(f"{name}.href cannot contain whitespace, control characters, or backslashes")
    parsed = urlsplit(href)
    _port = parsed.port
    if not (
        (href.startswith("/") and not href.startswith("//"))
        or (
            re.match(r"https://", href, re.IGNORECASE)
            and parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        )
    ):
        raise ValueError(f"{name}.href must be HTTPS or a same-origin absolute path")


_REQUIRED_ATTRIBUTES: dict[str, frozenset[str]] = {
    name: frozenset(spec["catalog"]["required"])
    for name, spec in COMPONENT_CONTRACT.items()
    if "required" in spec.get("catalog", {})
}


def _required_attributes(name: str, attributes: dict[str, str]) -> frozenset[str]:
    if name == "Map":
        return frozenset() if "artifact_id" in attributes else frozenset({"markers"})
    return _REQUIRED_ATTRIBUTES.get(name, frozenset())


def _validate_button(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if "label" in attributes:
        _string(resolve_component_value(attributes["label"], data), "Button.label")
    if attributes.get("variant", "secondary") not in BUTTON_VARIANTS:
        raise ValueError("Button.variant must be primary, secondary, or ghost")
    if "href" in attributes:
        if {"call", "action", "value", "submit"} & attributes.keys():
            raise ValueError("Button.href cannot combine with action, submit, call or value")
        _validate_link_href(resolve_component_value(attributes["href"], data), "Button")
    if "call" in attributes:
        if {"action", "value", "href", "submit"} & attributes.keys():
            raise ValueError("Button.call cannot be combined with action or value")
        _string(resolve_component_value(attributes.get("label", ""), data), "Button.label")
        if not re.fullmatch(r"/[A-Za-z][A-Za-z0-9/_-]*/\{artifact_id\}(?:/[A-Za-z0-9_-]+)*", attributes["call"]):
            raise ValueError("Button.call must be a relative API path containing {artifact_id}")
        if not match_binding(attributes.get("input", "")) or not isinstance(
            resolve_component_value(attributes["input"], data), dict
        ):
            raise ValueError("Button.input must bind an object")
        if not match_binding(attributes.get("result", "")):
            raise ValueError("Button.result must bind artifact data")
    elif "action" in attributes:
        action = _string(resolve_component_value(attributes["action"], data), "Button.action")
        if action == "copy":
            if "submit" in attributes:
                raise ValueError("Button copy cannot submit a host action")
            if "label" not in attributes:
                raise ValueError("Button.label is required for action=copy")
            if "value" not in attributes or not isinstance(resolve_component_value(attributes["value"], data), str):
                raise ValueError("Button.value must be a string")
        elif "value" in attributes:
            raise ValueError("Button.value requires action=copy")
    elif "value" in attributes:
        raise ValueError("Button.value requires action=copy")
    if "call" not in attributes and any(key in attributes for key in ("input", "result")):
        raise ValueError("Button.input and result require call")


def _validate_image(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if ("src" in attributes) == ("file" in attributes):
        raise ValueError("Image requires exactly one of src or file")
    if "file" in attributes:
        _validate_attachment_binding("Image", attributes["file"], data)
        if "alt" not in attributes:
            raise ValueError("Image.file requires alt text; use an empty string only for decorative images")
    else:
        _string(resolve_component_value(attributes["src"], data), "Image.src")
    if "alt" in attributes and not isinstance(resolve_component_value(attributes["alt"], data), str):
        raise ValueError("Image.alt must be a string")
    fit = resolve_component_value(attributes.get("fit", "contain"), data)
    if not isinstance(fit, str) or fit not in {"contain", "cover"}:
        raise ValueError("Image.fit must be contain or cover")


def _validate_threshold(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Threshold.label")
    _numeric_rows(resolve_component_value(attributes["rows"], data), "Threshold")
    format_name = _format(attributes.get("format", "number"), attributes.get("currency"), "Threshold")
    if format_name == "text":
        raise ValueError("Threshold.format must be number, currency, or percent")
    minimum, maximum, step, initial = (
        _numeric_attribute(attributes[key], data, f"Threshold.{key}") for key in ("min", "max", "step", "initial")
    )
    _validate_slider_range("Threshold", minimum, maximum, step)
    if not minimum <= initial <= maximum:
        raise ValueError("Threshold.initial must be within the range")
    if not all(_is_step_aligned(value - minimum, step) for value in (maximum, initial)):
        raise ValueError("Threshold.max and initial must align to step from min")


def _validate_text_and_list_flags(name: str, attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    if name in {"Text", "List"} and attributes.get("required", "false") not in {"true", "false"}:
        raise ValueError(f"{name}.required must be true or false")
    if name == "Text" and attributes.get("required") == "true" and "value" not in attributes:
        raise ValueError("Required Text requires a value")
    if name == "Text" and "value" in attributes:
        value = resolve_component_value(attributes["value"], data)
        if not isinstance(value, str) or (attributes.get("required") == "true" and not value.strip()):
            raise ValueError("Text.value must be a string, non-empty when required")
    if name == "List" and attributes.get("required") == "true":
        if "items" not in attributes:
            raise ValueError("Required List requires items")
        items = _bound_array(attributes, "items", data, name)
        if not items or any(not isinstance(item, str) or not item.strip() for item in items):
            raise ValueError("Required List items must be non-empty strings")
    if name == "Text" and attributes.get("preserve_whitespace", "false") not in {"true", "false"}:
        raise ValueError("Text.preserve_whitespace must be true or false")
    if name == "Text" and "format" in attributes:
        if attributes["format"] != "date" or attributes.get("date_style", "medium") not in {"short", "medium", "long"}:
            raise ValueError("Text date display requires format=date and date_style=short, medium, or long")
        value = resolve_component_value(attributes.get("value", ""), data)
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("Text date value must be YYYY-MM-DD")
        date.fromisoformat(value)


def _validate_attachment_component(name: str, attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), f"{name}.label")
    _validate_attachment_binding(name, attributes["file"], data)
    if "captions" in attributes:
        if not match_binding(attributes["captions"]):
            raise ValueError("Video.captions must bind an array from example_data")
        _validate_video_captions(resolve_component_value(attributes["captions"], data))


def _validate_grid(attributes: dict[str, str]) -> None:
    if attributes.get("columns", "2") not in {"1", "2", "3", "4", "auto"}:
        raise ValueError("Grid.columns must be 1, 2, 3, 4, or auto")
    if attributes.get("gap", "md") not in GAPS:
        raise ValueError("Grid.gap must be none, xs, sm, md, or lg")


def _validate_metric(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Metric.label")
    format_name = attributes.get("format", "text")
    _format(format_name, attributes.get("currency"), "Metric")
    if "decimal_places" in attributes and attributes["decimal_places"] not in {"0", "1", "2", "3", "4"}:
        raise ValueError("Metric.decimal_places must be an integer from 0 through 4")
    if attributes.get("locale", "en-US") not in {"en-US", "browser"}:
        raise ValueError("Metric.locale must be en-US or browser")
    if attributes.get("percent_scale", "fraction") not in {"fraction", "whole"}:
        raise ValueError("Metric.percent_scale must be fraction or whole")
    if "percent_scale" in attributes and format_name != "percent":
        raise ValueError("Metric.percent_scale requires format=percent")
    if "rows" in attributes:
        _validate_metric_aggregate(attributes, data)
    else:
        if "value" not in attributes or {"aggregate", "field"} & attributes.keys():
            raise ValueError("Metric requires value or rows with aggregate")
        _scalar(resolve_component_value(attributes["value"], data), format_name, "Metric.value")
    if {"min", "max"} & attributes.keys():
        if "rows" in attributes:
            raise ValueError("Metric bounds require a direct numeric value")
        numeric = _number(resolve_component_value(attributes["value"], data), "Metric.value")
        minimum = _numeric_attribute(attributes["min"], data, "Metric.min") if "min" in attributes else -math.inf
        maximum = _numeric_attribute(attributes["max"], data, "Metric.max") if "max" in attributes else math.inf
        if not minimum <= numeric <= maximum:
            raise ValueError("Metric.value must be within its bounds")
    if attributes.get("tone", "neutral") not in {"neutral", "positive", "warning", "critical"}:
        raise ValueError("Metric.tone must be neutral, positive, warning, or critical")


def _validate_form(attributes: dict[str, str]) -> None:
    for key in ("title", "submit_label"):
        if key in attributes:
            _string(attributes[key], f"Form.{key}")
            if "{{" in attributes[key]:
                raise ValueError(f"Form.{key} must be literal")


def _validate_link(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Link.label")
    _validate_link_href(resolve_component_value(attributes["href"], data), "Link")


def _validate_accordion(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["title"], data), "Accordion.title")
    if attributes.get("open", "false") not in {"true", "false"}:
        raise ValueError("Accordion.open must be true or false")


def _validate_titled_section(name: str, attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    key = "label" if name in {"Tabs", "Steps"} else "title"
    _string(resolve_component_value(attributes[key], data), f"{name}.{key}")


def _validate_status_options(attributes: dict[str, str], data: dict[str, JsonValue], label: JsonValue) -> None:
    options = _bound_array(attributes, "options", data, "Status")
    seen = set()
    for option in options:
        if not isinstance(option, dict) or set(option) != {"value", "label", "tone"}:
            raise ValueError("Status options require value, label, and tone")
        value = _string(option["value"], "Status option value")
        _string(option["label"], "Status option label")
        _tone(option["tone"], "Status option")
        if value in seen:
            raise ValueError("Status options must have unique values")
        seen.add(value)
    if label not in seen:
        raise ValueError("Status.label must match an available option value")
    if "tone" in attributes:
        raise ValueError("Status options own their tones")


def _validate_status_or_progress(name: str, attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    label = resolve_component_value(attributes["label"], data)
    _string(label, f"{name}.label")
    if name == "Status" and "options" in attributes:
        _validate_status_options(attributes, data, label)
    _tone(resolve_component_value(attributes.get("tone", "neutral"), data), name)
    if name == "Progress":
        value = _numeric_attribute(attributes["value"], data, "Progress.value")
        if not 0 <= value <= 1:
            raise ValueError("Progress.value must be a ratio between 0 and 1")


def _validate_diagram(attributes: dict[str, str], data: dict[str, JsonValue]) -> None:
    _string(resolve_component_value(attributes["label"], data), "Diagram.label")
    if attributes.get("direction", "LR") not in {"LR", "TB"}:
        raise ValueError("Diagram.direction must be LR or TB")
    DiagramGraph.model_validate(resolve_component_value(attributes["graph"], data))


def _validate_series_chart_component(
    name: str,
    attributes: dict[str, str],
    data: dict[str, JsonValue],
    *,
    null_series_gaps: bool,
    row_limit: int | None,
) -> None:
    if attributes.get("stacked", "false") not in {"true", "false"}:
        raise ValueError("BarChart.stacked must be true or false")
    if attributes.get("horizontal", "false") not in {"true", "false"}:
        raise ValueError("BarChart.horizontal must be true or false")
    _validate_chart_series(
        name,
        attributes,
        data,
        null_series_gaps=null_series_gaps and name != "HeatmapChart",
        row_limit=row_limit,
    )


def _validate_row_chart_component(
    name: str, attributes: dict[str, str], data: dict[str, JsonValue], *, row_limit: int | None
) -> None:
    if {"label_key", "stacked", "group_key", "horizontal"} & attributes.keys():
        raise ValueError(f"{name} label_key, stacked, group_key and horizontal require series metadata")
    _validate_value_format(name, attributes)
    rows = _numeric_rows(resolve_component_value(attributes["rows"], data), name, row_limit=row_limit)
    if name == "DonutChart":
        values = [value for _, value in rows]
        if any(value < 0 for value in values) or not values or not 0 < sum(values) < math.inf:
            raise ValueError("DonutChart requires nonnegative values and a positive finite total")


_SERIES_CHART_COMPONENTS = frozenset({"BarChart", "LineChart", "ScatterChart", "BubbleChart", "HeatmapChart"})
_ROW_CHART_COMPONENTS = frozenset({"BarChart", "LineChart", "DonutChart"})

# Components whose value checks need only their attributes and bound data.
_COMPONENT_VALUE_VALIDATORS: dict[str, Callable[[dict[str, str], dict[str, JsonValue]], object]] = {
    "Button": _validate_button,
    "Image": _validate_image,
    "Grid": lambda attributes, _data: _validate_grid(attributes),
    "Metric": _validate_metric,
    "Filter": _validate_filter,
    "Form": lambda attributes, _data: _validate_form(attributes),
    "Input": form_input_definition,
    "Table": _validate_table,
    "Link": _validate_link,
    "Accordion": _validate_accordion,
    "Timeline": _validate_timeline,
    "Kanban": _validate_kanban,
    "Calendar": _validate_calendar,
    "Diagram": _validate_diagram,
    "Map": _validate_map,
    "Threshold": _validate_threshold,
    "WaterfallChart": _validate_waterfall,
    "BeeswarmChart": _validate_beeswarm,
}


def _validate_component_specific_values(
    name: str,
    attributes: dict[str, str],
    data: dict[str, JsonValue],
    *,
    null_series_gaps: bool,
    row_limit: int | None,
) -> None:
    if name in {"Audio", "Video", "Document", "File"}:
        _validate_attachment_component(name, attributes, data)
    elif name in {"Tabs", "Tab", "Steps", "Step"}:
        _validate_titled_section(name, attributes, data)
    elif name in {"Status", "Progress"}:
        _validate_status_or_progress(name, attributes, data)
    elif name in _SERIES_CHART_COMPONENTS and "series" in attributes:
        _validate_series_chart_component(name, attributes, data, null_series_gaps=null_series_gaps, row_limit=row_limit)
    elif name in _ROW_CHART_COMPONENTS:
        _validate_row_chart_component(name, attributes, data, row_limit=row_limit)
    elif (validator := _COMPONENT_VALUE_VALIDATORS.get(name)) is not None:
        validator(attributes, data)


def validate_component_values(
    name: str,
    attributes: dict[str, str],
    data: dict[str, JsonValue],
    *,
    null_series_gaps: bool = False,
    row_limit: int | None = CHART_ROW_LIMIT,
) -> None:
    """Reject invalid bindings before a definition or runtime instance is persisted.

    ``null_series_gaps`` accepts null series values as gaps on line, bar, scatter and bubble charts,
    whose shared renderers draw them as gaps. Heatmaps, donuts and metric aggregates never accept nulls.
    ``row_limit`` is the chart row ceiling; only a ref-bound line chart lifts it (``None``). Waterfall and
    beeswarm charts keep their own fixed ceilings instead.
    """
    _validate_text_and_list_flags(name, attributes, data)
    allowed = COMPONENT_ATTRIBUTES.get(name)
    if allowed is None:
        return
    rows = attributes.get("rows")
    if rows is not None and match_binding(rows) and not isinstance(resolve_component_value(rows, data), list):
        raise ValueError(f"{name}.rows binding must resolve to an array")
    if name == "WaterfallChart" and "total" in attributes:
        raise ValueError(WATERFALL_TOTAL_IS_COMPUTED)
    unknown = set(attributes) - allowed
    if unknown:
        raise ValueError(f"{name} has unsupported attributes: {', '.join(sorted(unknown))}")
    missing = _required_attributes(name, attributes) - attributes.keys()
    if missing:
        raise ValueError(f"{name} requires attributes: {', '.join(sorted(missing))}")
    _validate_component_specific_values(name, attributes, data, null_series_gaps=null_series_gaps, row_limit=row_limit)
