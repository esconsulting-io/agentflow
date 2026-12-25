"""Public event previews and their private, unbounded tool results."""

import json
import math
from typing import Any

from agentflow_core.artifacts.child_drafts import artifact_draft_placeholder
from agentflow_core.config.settings import settings
from agentflow_core.utils.serialization import safe_json_serialize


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


MAX_TOOL_EVENT_CONTENT_CHARS = settings.AGENTFLOW_TOOL_EVENT_MAX_CHARS


# Worst-case characters a single source character can expand to in a compact
# JSON string body: a control char escaped as ``\uXXXX``. Used to derive a
# cheap upper bound on the encoded length of a ``str`` without encoding it.
_JSON_STR_MAX_CHAR_EXPANSION = 6


def _definitely_within_cap(value: Any) -> bool:
    """True only when ``value``'s compact-JSON length is provably <= the cap.

    Streaming token deltas are almost always a short ``str`` (or a JSON
    scalar) that cannot approach ``MAX_TOOL_EVENT_CONTENT_CHARS``. For those
    we can bound the encoded size from a cheap ``len`` without walking the
    value or running a full ``json.dumps`` purely to length-check it.

    The bound is intentionally conservative: it never reports ``True`` for a
    value whose encoded form could exceed the cap, so the truncation branch
    is preserved exactly for genuinely large content.
    """
    if value is None or isinstance(value, (bool, int)):
        # Compact JSON for these contains no escaping, so the decimal/repr
        # length is an exact upper bound (matters only for pathological ints).
        return len(str(value)) <= MAX_TOOL_EVENT_CONTENT_CHARS
    if isinstance(value, float):
        return math.isfinite(value) and len(str(value)) <= MAX_TOOL_EVENT_CONTENT_CHARS
    if isinstance(value, str):
        # Every source char expands to at most ``\uXXXX`` plus the two
        # surrounding quotes; if even that worst case fits, the real
        # encoding does too.
        return len(value) * _JSON_STR_MAX_CHAR_EXPANSION + 2 <= MAX_TOOL_EVENT_CONTENT_CHARS
    return False


def bounded_tool_result_to_jsonable(value: Any, *, retain_full_result: bool = True) -> Any:
    """Build a public size-limited value, optionally carrying the original for executor persistence."""
    if isinstance(value, _ClientBoundedToolResult):
        return value if retain_full_result else dict(value)
    if _definitely_within_cap(value):
        return safe_json_serialize(value)
    jsonable = safe_json_serialize(value)
    try:
        encoded = json.dumps(jsonable, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        encoded = str(jsonable)
    if len(encoded) <= MAX_TOOL_EVENT_CONTENT_CHARS:
        return jsonable
    preview_payload = {
        "truncated": True,
        "original_type": type(jsonable).__name__,
        "preview": encoded[:MAX_TOOL_EVENT_CONTENT_CHARS],
        "omitted_chars": len(encoded) - MAX_TOOL_EVENT_CONTENT_CHARS,
    }
    if not retain_full_result:
        return preview_payload
    return _ClientBoundedToolResult(preview_payload, jsonable)
