"""
Artifact lifecycle decorator and registry.

Mirrors ``@tool`` and ``@context_block``: each artifact type is registered
at import time via the ``@artifact`` decorator wrapping a summary-builder
function.  The registry is consumed by the context writer to produce
``system_context`` conversation parts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Artifact:
    """Lifecycle spec for a single artifact type."""

    type_name: str
    summary_fn: Callable[[dict[str, Any], dict[str, Any]], str | None]
    actions: dict[str, str | None]
    default_status: str
    enrichable: bool


ARTIFACTS: dict[str, Artifact] = {}


def artifact(
    type: str,
    *,
    actions: dict[str, str | None] | None = None,
    default_status: str = "draft",
    enrichable: bool = False,
) -> Callable:
    """Register an artifact lifecycle spec.

    The decorated function is the summary builder: ``(content, state) -> str``.

    ``actions`` maps *action_name* → *timestamp_key*.  The action name doubles
    as the state key checked via ``state.get(action_name)``.  A ``None``
    timestamp key means the action has no ``_at`` field (e.g. ``deleted``).
    """

    def decorator(fn: Callable) -> Callable:
        ARTIFACTS[type] = Artifact(
            type_name=type,
            summary_fn=fn,
            actions=actions or {},
            default_status=default_status,
            enrichable=enrichable,
        )
        return fn

    return decorator


def derive_status(spec: Artifact, state: dict[str, Any]) -> str:
    """Derive human-readable status from artifact state using the spec's actions."""
    for action_name in reversed(list(spec.actions)):
        if state.get(action_name):
            return action_name
    return spec.default_status
