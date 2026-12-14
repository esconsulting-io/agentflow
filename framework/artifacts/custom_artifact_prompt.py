"""Build the MDX teaching prompt shared by the catalog API and the artifact lookup tool."""

from __future__ import annotations

import json

from framework.artifacts.a2mdx_components import MAP_COUNTRY_IDS
from framework.artifacts.a2mdx_diagram import DiagramGraph
from framework.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_TITLE_GUIDANCE,
    a2mdx_asset_references,
    component_data_contracts,
    enum_bound_data_keys,
    validate_custom_artifact_runtime_data,
)

_ASSET_CONTRACT = (
    "Image, Audio, Video and caption file references must use real attachments uploaded or generated in the "
    "current conversation, with a compatible file type. Example file IDs do not grant access in another chat. "
    "The server rejects unavailable or incompatible references before saving. Correct the reported file fields "
    "and retry; do not present rejected content or claim a save.\n"
)
_ENUM_CONSTRAINTS_TEMPLATE = (
    "\nThese keys drive how the renderer presents the artifact and accept only a fixed set of values:\n\n"
    "{allowed}\n\n"
    "Choose each of them to match the meaning of the value it accompanies in the data you are emitting.\n"
    "Never copy the example's choice when your content means something else.\n"
)

_CALENDAR_ROW_CONTRACT = """
Calendar row contract overrides the representative row shape for root data keys:
{keys}.
Each event requires unique nonempty string id/title/start/end. Optional fields: boolean all_day, nonempty string
description/location. Timed start/end require valid ISO timestamps with seconds and an explicit Z or numeric
timezone offset, at most millisecond precision. all_day=true requires YYYY-MM-DD civil dates with exclusive end.
End must be after start. Maximum 200 events. Optional fields may differ across events; timed and all-day records
may share one array. Do not invent or add other event fields. Root keys and unrelated data retain their example shape.
"""

_TABLE_ROW_CONTRACT = """
Table row contract overrides representative row shapes for root data keys: {keys}.
Rows are read-only flat objects of scalar/null values; every declared column key must exist. Rows do not require
an invented id. If the declared row-key field is supplied, it must be a unique nonempty string. Column formats own
the cell types and units. Preserve natural supplied data; do not inject row identifiers or fabricate cells.
"""

_TABLE_COLUMN_CONTRACT = """
Table column contract overrides representative metadata shapes for root keys: {keys}.
Supply an actual array of 1–20 objects, each with unique nonempty key and nonempty label, optional format and currency.
Allowed formats are text, number, currency and percent; no other fields. JSON strings are not bound column arrays.
"""

_TIMELINE_ROW_CONTRACT = """
Timeline row contract overrides the representative row shape for root data keys: {keys}.
Each row requires unique nonempty string id and nonempty string title. Optional nonempty strings: date, description,
status. Optional tone requires status and must be neutral, positive, warning, critical, or info. Maximum 100 rows.
Optional fields may differ across rows; no other fields. Preserve array order and date text exactly as supplied.
"""

_KANBAN_CARD_CONTRACT = """
Kanban card contract overrides the representative row shape for root data keys: {keys}.
Each card requires unique nonempty string id, nonempty string title, and column matching an exact declared column id.
Optional nonempty strings: description, owner, priority, due. Maximum 200 cards. Optional fields may differ across
cards; no other fields. Preserve supplied order and wording; do not infer priority or parse due text into dates.
"""

_MAP_MARKER_CONTRACT = """
Map marker contract overrides the representative row shape for root data keys: {keys}.
Each marker requires finite numeric lat (-90..90) and lng (-180..180). Optional nonempty string label and id;
provided ids must be unique. Maximum 200 locations. Optional category is a nonempty string (at most 8 categories);
optional value is finite numeric and nonnegative. color_by="category" requires category on every marker;
color_by="value" uses a sequential spectrum and requires value on every marker. value_label and category_label
name these encodings; supplying both fields enables a Color by dropdown. State the value unit, source, time period
and geographic scope in accompanying content. size_by="value" requires value on every marker. Use one encoding only.
Optional details is an object with at most 32 simple field names. When Map has child detail components,
every marker must supply all details fields used
by the saved layout. Preserve those exact fields, attachment references and types. Other fields are unsupported.
Selection, grouping overlapping points, the location list, PNG and GeoJSON downloads are native; do not simulate them.
Map supports literal basemap="overview"|"light"|"streets" (default overview). Overview is bundled locally;
Light/Streets use free OpenFreeMap for detailed zoomable maps. No geocoding, routing, API key or paid fallback.
Polar coordinates remain exact and require World overview; detailed maps need network/WebGL.
"""

_MAP_REGION_CONTRACT = """
Map country-data contract overrides representative row shapes for root keys: {keys}.
Each row has exactly country and value. Country IDs are unique, uppercase and must use these supported bundled
outline IDs: {country_ids}.
Value is a finite number or null. Numeric zero is real data; null and unsupplied countries mean No data.
The native map owns shading, legend, hover details and exact-data downloads. Preserve supplied values;
do not geocode names, invent measurements, substitute zero for missing data, or add fields.
"""

_DIAGRAM_GRAPH_CONTRACT = """
Diagram graph contract overrides the representative example shape for root data keys:
{keys}. Graphs may have different node/edge counts and optional fields from the example,
including an empty graph. Node ids must be unique; edge ids must be unique. Every edge source/target must reference
a supplied node id. Preserve supplied ids, labels, descriptions, tones, direction and order; do not invent connections.
Each graph must satisfy this JSON Schema (topology references are additionally validated):
{schema}
"""

_ROW_CONTRACT_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("Calendar", _CALENDAR_ROW_CONTRACT),
    ("Table", _TABLE_ROW_CONTRACT),
    ("Table.columns", _TABLE_COLUMN_CONTRACT),
    ("Timeline", _TIMELINE_ROW_CONTRACT),
    ("Kanban", _KANBAN_CARD_CONTRACT),
    ("Map", _MAP_MARKER_CONTRACT),
    ("Map.regions", _MAP_REGION_CONTRACT),
    ("Diagram", _DIAGRAM_GRAPH_CONTRACT),
)

_TEACHING_PROMPT_TEMPLATE = """# {label}

{description}

Use this artifact when the user needs the finished result described above. The catalog owns the A2MDX renderer.
For a general request matching this template, when the user has not supplied a replacement dataset,
call create_artifact(artifact_type="{name}", use_template=true) with content omitted.
The server copies the complete saved example, including all rows and button wiring. Do not reconstruct it from this
representative shape. Use this only when that supplied data matches the request; preserve its demo labels and dates.
Do not generate a replacement dataset merely to satisfy required fields. Do not invent measurements, satellite
URLs or placeholder values. This default creation is one tool call, not a large XML response.
For changes afterward, use read_artifact and update_artifact on the saved ID.

For different authored data, emit exactly one raw `<{name}>` tag
whose body is a single valid JSON object containing runtime data only.
Use exactly this envelope, replacing the example values with the requested data while keeping the same keys and JSON
value types, except any component-owned row contracts below:

<{name}>
{example_json}
</{name}>
{constraints}
Example arrays show sample rows, not a fixed row count. Runtime arrays must satisfy the saved component contracts.
Outside explicit component-owned contracts, every row must retain the first example row's keys and JSON value types.

Do not wrap the tag or its JSON body in a Markdown fence or blockquote. Do not emit nested XML field tags,
A2MDX components, HTML, or Markdown in place of the JSON object. Use JSON escaping for quotes and line breaks
inside string values. Omit the id attribute so the server assigns it. Always close the outer tag with `</{name}>`.

Do not emit `mdx`, `source`, `catalog_id`, or `example_data` wrapper fields. Do not add, omit, or rename keys
outside the instance title and explicit row contracts below. Use only information supported by the conversation
and available context.
If a required value is unavailable, do not
emit the artifact; explain what is missing instead of inventing a value.
{row_contract}
{asset_contract}

Never emit or copy `<artifact-marker ...>` from conversation history: it is a server transport marker, not
creation syntax. Do not use a self-closing tag. New creation must not include `ref`, `artifact_id`, `type`,
or `stream_status` attributes.

To revise an existing instance, read its complete saved content with `read_artifact`, then call `update_artifact`
with the existing ID, the returned content_hash as expected_content_hash, and a focused patch or the complete revised
JSON object. Claim a save only after it returns saved=true. An artifact reference cannot save changes.
Preserve every field the user did not ask to change.
A self-closing `<artifact ref="art_existing_id" />` only presents saved content; it does not save a revision.

{title_guidance}
"""


def _compact_teaching_example(example_data: dict, *, label: str, mdx_source: str) -> dict:
    """Shorten each list independently to one row when the shortened data still validates."""
    example = {"title": label, **example_data}
    # Compact independently so one component constraint does not retain unrelated large datasets.
    for key, value in example_data.items():
        if not isinstance(value, list) or len(value) < 2:
            continue
        candidate = {**example, key: value[:1]}
        try:
            validate_custom_artifact_runtime_data(example_data, candidate, mdx_source=mdx_source)
        except ValueError:
            continue
        example = candidate
    return example


def _enum_constraints(mdx_source: str) -> str:
    constrained = enum_bound_data_keys(mdx_source)
    if not constrained:
        return ""
    allowed = "\n".join(
        f"- `{key}` must be exactly one of: {', '.join(values)}" for key, values in sorted(constrained.items())
    )
    return _ENUM_CONSTRAINTS_TEMPLATE.format(allowed=allowed)


def _row_contracts(contracts: dict[str, set[str]]) -> str:
    """Concatenate the component-owned row contracts for every component the source binds."""
    row_contract = ""
    for component, template in _ROW_CONTRACT_TEMPLATES:
        keys = contracts.get(component)
        if not keys:
            continue
        extra: dict[str, str] = {}
        if component == "Map.regions":
            extra["country_ids"] = json.dumps(sorted(MAP_COUNTRY_IDS))
        elif component == "Diagram":
            extra["schema"] = json.dumps(DiagramGraph.model_json_schema(), ensure_ascii=False)
        row_contract += template.format(keys=json.dumps(sorted(keys)), **extra)
    return row_contract


def build_custom_artifact_mdx_teaching_prompt(
    *,
    name: str,
    label: str,
    description: str,
    example_data: dict,
    mdx_source: str,
) -> str:
    """Teach the LLM to emit runtime data while the catalog owns presentation."""
    validate_custom_artifact_runtime_data(example_data, example_data, mdx_source=mdx_source)
    example = _compact_teaching_example(example_data, label=label, mdx_source=mdx_source)
    example_json = json.dumps(example, indent=2, ensure_ascii=False)
    constraints = _enum_constraints(mdx_source)
    contracts = component_data_contracts(mdx_source)
    asset_contract = _ASSET_CONTRACT if a2mdx_asset_references(mdx_source, example_data) else ""
    return _TEACHING_PROMPT_TEMPLATE.format(
        name=name,
        label=label,
        description=description,
        example_json=example_json,
        constraints=constraints,
        row_contract=_row_contracts(contracts),
        asset_contract=asset_contract,
        title_guidance=CUSTOM_ARTIFACT_TITLE_GUIDANCE,
    )
