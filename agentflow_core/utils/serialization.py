"""Serialization utilities for tool results and JSON handling."""

from collections.abc import Mapping
import inspect
import json
import re
from typing import Any

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data

logger = get_logger()


def safe_json_loads(json_str: str | Any, context: str | None = None) -> Any:
    """
    Parse a JSON string after stripping surrounding whitespace and a whole-payload code fence.

    Args:
        json_str: The JSON string to parse (or any other type)
        context: Optional context string for logging (e.g., "planning_result", "tool_response")

    Returns:
        The parsed JSON value. A non-string input, or a string that is not valid JSON, is returned unchanged.
    """
    if not isinstance(json_str, str):
        return json_str

    try:
        return json.loads(cleanup_json_response(json_str))
    except json.JSONDecodeError as e:
        logger.debug(
            "JSON parsing failed; returning the input unchanged",
            event="serialization.json_parse_failed",
            data={"context": context, **exception_log_data(e)},
        )
        return json_str


def cleanup_json_response(json_str: str) -> str:
    """Clean up JSON response string by removing markdown code blocks and whitespace.

    Args:
        json_str: The JSON string to clean up

    Returns:
        Cleaned JSON string
    """
    # Remove any leading/trailing whitespace
    cleaned = json_str.strip()

    # Strip fenced code blocks with optional language tag (```json, ```JSON, ```).
    # This is intentionally conservative: it only strips if the whole payload looks fenced.
    fenced = re.fullmatch(r"```[a-zA-Z0-9_-]*\s*\n([\s\S]*?)\n```", cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()

    return cleaned.strip()


_JSON_SCALAR_TYPES = (str, int, float, bool)
_MAX_JSON_CONTAINER_DEPTH = 128


def safe_json_serialize(
    obj: Any,
    *,
    max_depth: int | None = 6,
    _seen: set[int] | None = None,
    _depth: int = 0,
) -> Any:
    """
    Safely serialize objects to JSON, handling problematic types.

    Args:
        obj: Object to serialize
        max_depth: Nesting depth past which values become ``"<type>"`` placeholders.
            ``None`` disables the depth cap for complete wire payloads; cycle detection
            and non-JSON-native handling still apply.

    Returns:
        JSON-serializable representation of the object
    """
    # Fast path for JSON-native scalars (str/int/float/bool/None). These are
    # the vast majority of values in a typical SSE event payload and must
    # bypass the cycle bookkeeping and introspection machinery below.
    if obj is None or isinstance(obj, _JSON_SCALAR_TYPES):
        return obj

    # Reject oversized nesting explicitly; never turn partial approval arguments
    # into a seemingly valid JSON payload or exhaust the interpreter stack.
    # The root container is level one (_depth=0).
    if _depth >= _MAX_JSON_CONTAINER_DEPTH:
        raise ValueError(f"SSE JSON nesting exceeds {_MAX_JSON_CONTAINER_DEPTH} levels")

    if _seen is None:
        _seen = set()

    # Bound object introspection, not native JSON envelopes and payloads.
    if max_depth is not None and _depth > max_depth and type(obj) not in (dict, list, tuple, set):
        return f"<{type(obj).__name__}>"
    obj_id = id(obj)
    if obj_id in _seen:
        return f"<cycle:{type(obj).__name__}>"
    _seen.add(obj_id)
    try:
        # Handle basic JSON-serializable containers first.
        # MappingProxyType and other Mapping views are not isinstance(..., dict)
        # and must become plain dicts — deepcopy/pickle of mappingproxy fails.
        if isinstance(obj, Mapping):
            return {
                k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, max_depth=max_depth) for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple, set)):
            return [safe_json_serialize(item, _seen=_seen, _depth=_depth + 1, max_depth=max_depth) for item in obj]

        # Prefer Pydantic BaseModel serialization when available to avoid deep, non-serializable internals
        if hasattr(obj, "model_dump") and callable(obj.model_dump):
            return safe_json_serialize(obj.model_dump(mode="json"), _seen=_seen, _depth=_depth + 1, max_depth=max_depth)

        # Handle async generators and other async objects
        if inspect.isasyncgen(obj):
            return f"<async_generator: {type(obj).__name__}>"
        elif inspect.iscoroutine(obj):
            return f"<coroutine: {type(obj).__name__}>"
        elif inspect.isgenerator(obj):
            return f"<generator: {type(obj).__name__}>"
        elif callable(obj):
            return f"<callable: {type(obj).__name__}>"

        # Handle complex objects
        if hasattr(obj, "__dict__"):
            try:
                # Try to convert to dict
                return {
                    k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, max_depth=max_depth)
                    for k, v in obj.__dict__.items()
                }
            except (TypeError, ValueError, AttributeError):
                return f"<object: {type(obj).__name__}>"

        # Avoid exhausting arbitrary iterables (could be infinite, stateful, or expensive).
        if hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes, dict, list, tuple, set)):
            return f"<iterable: {type(obj).__name__}>"

        # Try standard JSON serialization
        try:
            json.dumps(obj)
            return obj
        except (TypeError, ValueError):
            return str(obj)
    finally:
        # Treat _seen as a recursion stack, not a global visited set, so shared references
        # across siblings don't get misclassified as cycles.
        _seen.discard(obj_id)
