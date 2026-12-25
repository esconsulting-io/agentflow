"""Resolve a tool function's type hints, naming any annotation that can't be resolved."""

from collections.abc import Callable
import inspect
from typing import Any, get_type_hints

from agentflow_core.exceptions import MalformedSchemaError


def _resolve_tool_type_hints(tool_name: str, func: Callable[..., Any]) -> dict[str, Any]:
    try:
        return get_type_hints(func, include_extras=True)
    except NameError as exc:
        unresolved = [
            name
            for name, annotation in inspect.get_annotations(func, eval_str=False).items()
            if isinstance(annotation, str)
        ]
        fields = ", ".join(unresolved) or "unknown"
        raise MalformedSchemaError(f"Tool {tool_name!r} has unresolved type annotations for {fields}: {exc}") from exc
