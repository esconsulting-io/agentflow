"""Present the same stored tool response in live history, replay and completion notices."""

from typing import Any

from agentflow_core.execution_contract import (
    is_execution_request_part_type,
    is_execution_response_part_type,
    response_part_type_for_request,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.stored_tool_results import sub_agent_result_for_parent, tool_result_from_storage
from agentflow_core.tool_results.result_serialization import (
    ToolResultSource,
    cached_tool_result_summary,
    completed_without_output_tool_result,
    validate_retrieval_source,
)

logger = get_logger()


def _retrieval_source_for_response_or_pending_request_part_or_none(part: Any) -> str | None:
    """Return the get_cached_result source for a response row or pending request row.

    History rebuild can synthesize a tool message from a request row when the
    matching response row is not present yet. In that pending case, the request
    part maps to the response source that will hydrate the same tool_call_id
    once the async response write lands.
    """
    part_type = getattr(part, "part_type", None)
    if not isinstance(part_type, str):
        logger.warning(
            "Execution part is missing part_type; skipping retrieval hint",
            event="history_rebuild.invalid_retrieval_source",
            data={"part_id": getattr(part, "id", None), "call_id": getattr(part, "call_id", None)},
        )
        return None
    if is_execution_response_part_type(part_type):
        return validate_retrieval_source(part_type)
    if is_execution_request_part_type(part_type):
        return validate_retrieval_source(response_part_type_for_request(part_type))
    logger.warning(
        f"Unsupported execution part_type for retrieval source: {part_type!r}; skipping retrieval hint",
        event="history_rebuild.invalid_retrieval_source",
        data={"part_id": getattr(part, "id", None), "call_id": getattr(part, "call_id", None)},
    )
    return None


def _tool_result_to_json_string_with_retrieval_source(
    result: Any,
    *,
    source_part: Any,
    tool_name: str | None,
    tool_call_id: str | None,
    error_result: bool = False,
    retrieval_view: str = "result",
) -> str:
    retrieval_source = _retrieval_source_for_response_or_pending_request_part_or_none(source_part)
    if retrieval_source == "sub_agent_response":
        result = sub_agent_result_for_parent(result)
    return ToolResultSource(
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        retrieval_source=retrieval_source,
        retrieval_view=retrieval_view,
    ).to_json(result, error_result=error_result)


def _completed_without_output_content(tool_name: str | None, tool_call_id: str | None) -> str:
    return ToolResultSource(tool_name=tool_name, tool_call_id=tool_call_id).to_json(
        completed_without_output_tool_result(tool_name)
    )


def _is_completed_without_output_marker(output_data: Any, tool_name: str | None) -> bool:
    return isinstance(output_data, dict) and output_data == completed_without_output_tool_result(tool_name)


def format_tool_response_content(part: Any) -> str:
    """Serialize a persisted tool_response part's output into a tool-message content string.

    Routes through ``tool_result_to_json_string`` so the sub-agent rebuild
    applies the same size-bounding as the root rebuild (``_build_tool_result``)
    and the live ``ToolExecutor.execute()`` path —
    an oversized result must be truncated identically on rebuild and live.

    A ``cache=`` tool's compact summary wins over the full ``output_data`` for
    the same reason it does in the root rebuild: the payload is already in the
    result cache, so replaying it inline into a re-delegated sub-agent's scoped
    history is pure token waste.
    """
    cached = cached_tool_result_summary(part)
    if cached is not None:
        return _tool_result_to_json_string_with_retrieval_source(
            cached,
            retrieval_view="summary",
            source_part=part,
            tool_name=part.tool_name,
            tool_call_id=part.call_id,
        )
    if _is_completed_without_output_marker(part.output_data, part.tool_name) or (
        part.status == "completed" and part.output_data is None
    ):
        return _completed_without_output_content(part.tool_name, part.call_id)
    if part.output_data is not None:
        return _tool_result_to_json_string_with_retrieval_source(
            tool_result_from_storage(part.output_data, metadata=getattr(part, "extra_metadata", None)),
            source_part=part,
            tool_name=part.tool_name,
            tool_call_id=part.call_id,
            error_result=part.status == "failed",
        )
    if part.error_info is not None:
        return _tool_result_to_json_string_with_retrieval_source(
            part.error_info,
            source_part=part,
            tool_name=part.tool_name,
            tool_call_id=part.call_id,
            error_result=True,
        )
    return part.content or ""
