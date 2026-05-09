"""GraphQL Source for the prompt-data pipeline.

``gql()`` wraps :func:`framework.utils.graphql_helper.execute_graphql` and
optionally extracts a value at a dotted path so block authors do not write
``data["x"]["y"]["z"]`` traversal in every fetch.

Path extraction is fail-loud: a missing segment raises ``KeyError`` rather
than substituting a silent default. The pipeline's ``on_failure="degrade"``
mode catches the exception per-source and reports a degraded build — the
caller never sees a fabricated zero.
"""

from __future__ import annotations

from typing import Any

from framework.utils.graphql_helper import execute_graphql


async def gql(
    query: str,
    *,
    operation_name: str,
    variables: dict[str, Any] | None = None,
    path: str | None = None,
    tool_name: str = "prompt_block",
) -> Any:
    """Execute a GraphQL query and optionally extract a dotted-path value.

    Args:
        query: The GraphQL query/mutation string.
        operation_name: GraphQL operation name (required for trace attribution).
        variables: Optional variables dict.
        path: Dotted path into the response (e.g. ``"tasks.pagination.total"``).
            ``None`` returns the full response dict.
        tool_name: Telemetry attribution; defaults to ``"prompt_block"``.

    Returns:
        The full response dict when ``path`` is ``None``, else the value at
        ``path``.

    Raises:
        KeyError: If ``path`` is set and any segment is missing from the
            response. The pipeline catches this in ``on_failure="degrade"``.
    """
    response = await execute_graphql(
        operation_name,
        query,
        variables=variables,
        tool_name=tool_name,
    )
    if path is None:
        return response
    current: Any = response
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            raise KeyError(f"path {path!r} not found in GraphQL response")
        current = current[segment]
    return current


__all__ = ["gql"]
