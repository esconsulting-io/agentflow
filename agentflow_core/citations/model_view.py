"""Give live tool results and replayed citation evidence the same model-visible content."""

from typing import Any

from agentflow_core.citations.handles import CitationHandleContractError
from agentflow_core.citations.kb_search_model_view import (
    KB_SEARCH_TOOL_NAME,
    build_kb_search_model_view,
    is_kb_search_result,
)
from agentflow_core.citations.web_model_view import build_web_search_model_view
from agentflow_core.domain_errors import ToolResultContractError
from agentflow_core.mcp_result_view import model_facing_mcp_result, model_facing_resource_result
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.serialization import safe_json_serialize

logger = get_logger()


def model_visible_tool_result(result: Any, *, tool_name: str | None) -> Any:
    """Return the part of a successful tool result the model reads.

    The streamed and persisted tool output stays the full result for the UI.
    Knowledge-base search, web search and MCP results project onto a model view;
    other tool results are already what the model reads. A retrieval outcome that is not a
    search result -- the completed-without-output marker, a cancellation, a
    denial, a size-capped preview -- passes through unchanged, as does a search
    result the view cannot project, so the model reads the raw bounded result
    rather than a serialization failure. Both
    decisions depend only on the result, so a live turn and its replay render
    the same bytes. Callers pass only successful results: a failed call's error
    payload reaches the model as the error it is.
    """
    if tool_name == "preview_presentation" and isinstance(result, dict):
        return {key: value for key, value in result.items() if key != "images"}
    if tool_name == "read_mcp_resource" and isinstance(result, dict) and "contents" in result:
        return model_facing_resource_result(result)
    if isinstance(result, dict) and result.get("type") == "mcp_tool_result":
        payload = result["result"]
        if not isinstance(payload, dict):
            raise ToolResultContractError("mcp_tool_result.result must be an object")
        return model_facing_mcp_result(result)
    if tool_name not in (KB_SEARCH_TOOL_NAME, "search_web"):
        return result
    # The JSON form is what persists and replays; rendering from it keeps the
    # live message and the rebuilt one on the same path.
    jsonable = safe_json_serialize(result)
    if tool_name == "search_web":
        if not (
            isinstance(jsonable, dict)
            and jsonable.get("type") == "search_web_result"
            and isinstance(jsonable.get("sources"), list)
        ):
            return jsonable
        return build_web_search_model_view(jsonable)
    if not is_kb_search_result(jsonable):
        return jsonable
    try:
        return build_kb_search_model_view(jsonable)
    except CitationHandleContractError:
        raise
    except Exception as exc:  # noqa: BLE001 - the raw result is always a valid rendering
        logger.warning(
            "KB search model view failed; rendering the raw result",
            event="tool_result.kb_model_view_failed",
            data={"tool_name": tool_name, **exception_log_data(exc)},
            exc_info=True,
        )
        return jsonable
