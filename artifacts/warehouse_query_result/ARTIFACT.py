"""Artifact for `execute_sql` tool results.

Tool-result driven: the agent emits only a cache ref tag, never hand-authored
result XML. The cache summarizer doubles as the artifact preview generator; the
same dict drives the chip + canvas render.

Row-count-aware behaviour:
    - total <= 10 rows  → preview includes every row, agent reasons inline
    - total >  10 rows  → preview includes 5 sample rows; full data lives in
                          ResultCache and renders in the canvas artifact
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import StateAction, artifact
from framework.registry import tool_registry
from framework.tools.result_summarizers import CACHED_RESULT_USAGE_HINT, TTL_CRM, register_cached_tool

_INLINE_ROW_THRESHOLD = 10
_SAMPLE_ROW_COUNT = 5

# Must stay in lockstep with the SPA's WarehouseQueryResultTag renderer
# (`WAREHOUSE_TYPE_FAMILY_VALUES`). The backend classifies the warehouse type
# into one of these families so the frontend keeps the exact family instead of
# re-inferring it from row values.
ColumnTypeFamily = Literal["numeric", "string", "temporal", "boolean", "variant", "binary"]


class WarehouseColumn(BaseModel):
    # Populated from the raw `execute_sql` tool result (`_columns_from_description`),
    # not from LLM-emitted XML. The SPA renderer reads only the known keys below, so
    # an additive column key the warehouse boundary starts emitting is benign — ignore
    # extras rather than turning every result into an error artifact.
    model_config = ConfigDict(extra="ignore")

    name: str = Field(description="Column name in display order (lowercased).")
    type: str | None = Field(default=None, description="Warehouse-native type name, when available.")
    type_family: ColumnTypeFamily | None = Field(
        default=None,
        description="Canonical type family the SPA renders with; None when the warehouse type is unmapped.",
    )
    nullable: bool | None = Field(default=None, description="Whether the warehouse reports the column as nullable.")
    precision: int | None = Field(default=None, description="Numeric precision, when available.")
    scale: int | None = Field(default=None, description="Numeric scale, when available.")


class WarehouseQueryResultContent(BaseModel):
    # This content is validated against the FULL raw `execute_sql` cache payload that the
    # streaming middleware inlines into the artifact tag (the summarizer output goes only to
    # the LLM). The producer tool lives in a different module, so forbidding extras turns any
    # benign additive return key (e.g. `row_count`) into an `ArtifactContentValidationError`
    # error artifact even though the data is fine. The SPA renders only the known keys below;
    # ignore (and drop) anything else.
    model_config = ConfigDict(extra="ignore")

    records: list[dict[str, Any]] = Field(default_factory=list, description="Returned result rows.")
    fields: list[str] = Field(default_factory=list, description="Column names in display order.")
    columns: list[WarehouseColumn] = Field(
        default_factory=list,
        description="Warehouse columns in display order, each with its derived type family.",
    )
    total: int | None = Field(default=None, description="Number of rows returned by the tool.")
    truncated: bool = Field(default=False, description="Whether the executed query hit its effective limit.")
    effective_limit: int | None = Field(default=None, description="LIMIT value that actually ran, if applicable.")
    sql_executed: str | None = Field(default=None, description="Validated SQL sent to the warehouse.")
    validation_issues: list[dict[str, str]] = Field(default_factory=list, description="Validator warnings/info.")
    query_id: str | None = Field(default=None, description="Warehouse query identifier, when available.")
    dialect: str | None = Field(default=None, description="SQL dialect discriminator.")


@artifact(
    artifact_type="warehouse_query_result",
    label="Query Result",
    icon="table_cells",
    default_status="Loaded",
    in_progress_status="Querying",
    actions={"downloaded": StateAction(timestamp_key="downloaded_at")},
    supports_streaming=False,
    display_mode="panel",
    export_formats=("csv", "xlsx"),
    default_export_format="xlsx",
    description="A SQL-aware table card for cached warehouse query rows. Surface it by emitting the ref tag after a warehouse SQL tool returns a cache_id.",
    content_schema=WarehouseQueryResultContent,
    agent=["MainAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Query Result:** `<warehouse_query_result ref="CACHE_ID" />` - emit after a warehouse SQL tool returns a cache_id.
    Use only for cached warehouse query rows. Do not hand-author rows, columns, SQL metadata, or result XML.
    """
    records = result.get("records") or []
    columns = result.get("columns") or []
    fields = result.get("fields") or [col["name"] for col in columns] or (list(records[0].keys()) if records else [])
    total = result.get("total")
    if total is None:
        total = len(records)
    effective_limit = result.get("effective_limit")
    truncated = bool(result.get("truncated", False))

    preview = records if total <= _INLINE_ROW_THRESHOLD else records[:_SAMPLE_ROW_COUNT]
    subtitle = f"{total} row{'s' if total != 1 else ''} × {len(fields)} col{'s' if len(fields) != 1 else ''}"
    if truncated:
        if effective_limit:
            subtitle = f"Returned {total} row{'s' if total != 1 else ''}; LIMIT {effective_limit} hit"
        else:
            subtitle = f"Returned {total} row{'s' if total != 1 else ''}; result limited"

    summary: dict[str, Any] = {
        "title": "Query result",
        "subtitle": subtitle,
        "total": total,
        "fields": fields,
        "columns": columns,
        "preview": preview,
        "sql_executed": result.get("sql_executed"),
        "truncated": truncated,
        "effective_limit": effective_limit,
        "validation_issues": result.get("validation_issues") or [],
        "query_id": result.get("query_id"),
        "dialect": result.get("dialect"),
        "usage": CACHED_RESULT_USAGE_HINT,
    }
    return summary


if tool_registry.get_tool("execute_sql") is not None:
    register_cached_tool(
        tool_name="execute_sql",
        summarizer=summarize,
        ttl_seconds=TTL_CRM,
        items_key="records",
    )
