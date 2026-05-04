"""Artifact for `execute_sql_query` tool results.

Tool-result driven (no LLM-emitted XML). The cache summarizer doubles as the
artifact preview generator; the same dict drives the chip + canvas render.

Row-count-aware behaviour:
    - total <= 10 rows  → preview includes every row, agent reasons inline
    - total >  10 rows  → preview includes 5 sample rows; full data lives in
                          ResultCache and renders in the canvas artifact
"""

from __future__ import annotations

from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import ALWAYS_CACHE, TTL_CRM, register_cached_tool

_INLINE_ROW_THRESHOLD = 10
_SAMPLE_ROW_COUNT = 5


@artifact(
    artifact_type="warehouse_query_result",
    label="Query Result",
    icon="table_cells",
    default_status="Loaded",
    streaming_status="Querying",
    supports_streaming=False,
    display_mode="canvas",
    description="A tabular view of rows returned by a warehouse SQL query.",
    # The producing tool `execute_sql_query` lives on SnowflakeAgent; the
    # `agent_artifacts` junction must include both so the canvas renders
    # whether MainAgent emits the result directly or hands off via the
    # sub-agent.
    agent=["MainAgent", "SnowflakeAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Query Result:**
    Tabular result returned by `execute_sql_query`. Reference by `art_xxx` (artifact id) or `cr_xxx` (cache id).
    To attach the query result to an outbound message, call `save_as_file(ref="<art_id or cr_id>", format="csv")` (or `"xlsx"`) and pass the returned `{file_id, name}` into the message's attachments array.
    """
    records = result.get("records") or []
    fields = result.get("fields") or (list(records[0].keys()) if records else [])
    total = result.get("total")
    if total is None:
        total = len(records)

    if total <= _INLINE_ROW_THRESHOLD:
        preview = records
        sample_only = False
    else:
        preview = records[:_SAMPLE_ROW_COUNT]
        sample_only = True

    summary: dict[str, Any] = {
        "title": "Query result",
        "subtitle": f"{total} row{'s' if total != 1 else ''} × {len(fields)} col{'s' if len(fields) != 1 else ''}",
        "total": total,
        "fields": fields,
        "columns": result.get("columns") or [],
        "preview": preview,
        "sample_only": sample_only,
        "sql_executed": result.get("sql_executed"),
        "truncated": result.get("truncated", False),
        "validation_issues": result.get("validation_issues") or [],
        "query_id": result.get("query_id"),
        "source": result.get("source"),
        "dialect": result.get("dialect"),
    }
    return summary


register_cached_tool(
    tool_name="execute_sql_query",
    summarizer=summarize,
    ttl_seconds=TTL_CRM,
    cache_threshold=ALWAYS_CACHE,
)
