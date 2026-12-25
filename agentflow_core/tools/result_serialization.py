"""Fit live tool results to the active model's budget and prepare them for history."""

from __future__ import annotations

import json
import re
from typing import Any

from agentflow_core.llm.model_registry import get_model_context_window
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tool_results.result_serialization import ToolResultSource, _ContextBoundToolResult

logger = get_logger()

KB_DOCUMENT_CONTEXT_WINDOW_FRACTION = 0.25
KB_DOCUMENT_RESPONSE_RESERVE_FRACTION = 0.10
KB_DOCUMENT_MESSAGE_OVERHEAD_TOKENS = 256
_KB_DOCUMENT_PAGE_HEADER = re.compile(
    r"(?:\*\*Next:\*\* start_line=\d+\n)?"
    r"\*\*Lines:\*\* (?P<start>\d+)-(?P<end>\d+) of (?P<total>\d+)\n\n\*\*Content:\*\*\n"
)
_KB_DOCUMENT_PAGE_TRAILER = re.compile(r"\n\n\*\*Next:\*\* start_line=\d+\Z")


def kb_document_context_budget_unavailable() -> _ContextBoundToolResult:
    """Return a compact failure when safe token accounting is unavailable."""
    return _ContextBoundToolResult(
        "The document could not be loaded safely because the model context budget could not be determined. "
        "Try again with a smaller max_lines value.",
        error_type="ContextBudgetUnavailable",
    )


def fit_kb_document_result_to_context_window(
    result: str,
    *,
    model: str,
    occupied_context_tokens: int = 0,
    response_reserve_tokens: int | None = None,
) -> _ContextBoundToolResult | str:
    """Fit a KB source result to the safe room remaining for the next request."""
    try:
        context_window = get_model_context_window(model)
    except Exception:  # noqa: BLE001 - never inject an unmeasured document
        logger.warning("Model context window lookup failed", event="tools.kb_budget_unavailable", exc_info=True)
        return kb_document_context_budget_unavailable()
    if context_window is None:
        return kb_document_context_budget_unavailable()
    response_reserve = max(
        int(context_window * KB_DOCUMENT_RESPONSE_RESERVE_FRACTION),
        response_reserve_tokens or 0,
    )
    available_tokens = context_window - occupied_context_tokens - response_reserve - KB_DOCUMENT_MESSAGE_OVERHEAD_TOKENS
    token_budget = min(int(context_window * KB_DOCUMENT_CONTEXT_WINDOW_FRACTION), available_tokens)
    if token_budget <= 0:
        return _ContextBoundToolResult(
            "The document could not be loaded into the model context because this conversation "
            "leaves no safe room for it. Start a new conversation or use a model with a larger context window.",
            error_type="ContextBudgetExceeded",
        )

    def _tokens(value: str) -> int:
        return count_local_tokens(model=model, text=json.dumps(value, ensure_ascii=False))

    try:
        result_tokens = _tokens(result)
    except Exception:  # noqa: BLE001 - never inject an unmeasured document
        logger.warning("Counting KB result tokens failed", event="tools.kb_budget_unavailable", exc_info=True)
        return kb_document_context_budget_unavailable()
    if result_tokens <= token_budget:
        return _ContextBoundToolResult(result)

    page_header = _KB_DOCUMENT_PAGE_HEADER.search(result)
    if page_header is None:
        return _ContextBoundToolResult(
            "The document page could not be safely truncated because its pagination metadata was missing. "
            "Try again with a smaller max_lines value.",
            error_type="ContextBudgetUnavailable",
        )

    # Estimate a prefix, align it to a complete extracted line, and publish the
    # exact next start_line in the header and as the last line. Head/tail previews
    # would make the omitted middle unrecoverable because the source tool's
    # original continuation advances past it.
    trailer = _KB_DOCUMENT_PAGE_TRAILER.search(result)
    content_end = trailer.start() if trailer is not None else len(result)
    keep_chars = max(1, int(len(result) * token_budget / result_tokens * 0.95))
    while keep_chars > 0:
        cut = result.rfind("\n", page_header.end(), min(keep_chars, content_end))
        if cut <= page_header.end():
            keep_chars //= 2
            continue
        retained_line_count = result[page_header.end() : cut].count("\n") + 1
        next_start_line = int(page_header.group("start")) + retained_line_count
        adjusted_header = (
            f"**Next:** start_line={next_start_line}\n"
            f"**Lines:** {page_header.group('start')}-{next_start_line - 1} of {page_header.group('total')}\n\n"
            "**Content:**\n"
        )
        next_line = f"\n\n**Next:** start_line={next_start_line}"
        candidate = result[: page_header.start()] + adjusted_header + result[page_header.end() : cut] + next_line
        try:
            if _tokens(candidate) <= token_budget:
                return _ContextBoundToolResult(candidate)
        except Exception:  # noqa: BLE001 - never inject an unmeasured document
            logger.warning("Counting KB result tokens failed", event="tools.kb_budget_unavailable", exc_info=True)
            return kb_document_context_budget_unavailable()
        keep_chars //= 2
    return _ContextBoundToolResult(
        "The document could not be loaded into the model context because the remaining safe token budget is too small. "
        "Start a new conversation or use a model with a larger context window.",
        error_type="ContextBudgetExceeded",
    )


def tool_result_to_json_string(
    result: Any,
    *,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
    retrieval_source: str | None = None,
    error_result: bool = False,
    retrieval_view: str = "result",
) -> str:
    """
    Serialize tool results/errors consistently into a JSON string suitable for
    conversation history.

    ``error_result`` is an explicit executor/rebuilder signal. Without it, dict
    keys named ``error_message`` or ``error_type`` are treated as ordinary tool
    output fields.
    """
    source = ToolResultSource(
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        retrieval_source=retrieval_source,
        retrieval_view=retrieval_view,
    )
    return source.to_json(result, error_result=error_result)
