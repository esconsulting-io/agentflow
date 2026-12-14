"""Public event previews and their private, unbounded tool results."""

from typing import Any

from framework.artifacts.child_drafts import artifact_draft_placeholder


class _ClientBoundedToolResult(dict):
    """Dict-shaped public preview that keeps the full value for internal cache/history paths.

    The complete value lives on ``_unbounded_tool_result`` until the executor
    extracts it for model history and persistence. Public event serialization
    sees only the bounded dictionary. Preserve this object until extraction;
    a plain dict copy would discard the complete value.
    """

    def __init__(
        self, preview_payload: dict[str, Any], unbounded_result: Any, *, artifact_private_result: bool = False
    ) -> None:
        super().__init__(preview_payload)
        self._unbounded_tool_result = unbounded_result
        self._artifact_private_result = artifact_private_result


def private_artifact_read_result(result: Any) -> _ClientBoundedToolResult:
    """Keep an authorized historical read exact internally while withholding its public page."""

    return _ClientBoundedToolResult(artifact_draft_placeholder(None), result, artifact_private_result=True)


def is_private_artifact_read_result(result: Any) -> bool:
    """Only the server-created preview carrier can mark a read private; JSON fields cannot."""
    return isinstance(result, _ClientBoundedToolResult) and result._artifact_private_result is True


def get_full_tool_result(result: Any) -> Any:
    """Extract a client preview's complete result for internal processing."""
    if isinstance(result, _ClientBoundedToolResult):
        return result._unbounded_tool_result
    return result


def is_client_bounded_preview(value: Any) -> bool:
    """Recognize the exact historical event-only envelope, which is not the full stored result."""
    return (
        isinstance(value, dict)
        and value.get("truncated") is True
        and value.keys() == {"truncated", "original_type", "preview", "omitted_chars"}
    )
