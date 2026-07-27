"""
GraphQL execution helper to reduce boilerplate in tool implementations.

Consolidates the common pattern of:
1. Getting the GraphQL client
2. Checking if client is available
3. Getting the bearer token
4. Executing with the default profile
"""

from typing import Any

from graphql import parse
from graphql.language import OperationDefinitionNode, OperationType

from framework.context.tool_context import get_bearer_token
from framework.exceptions import ToolError
from framework.services.graphql_client import get_graphql_client

DEFAULT_GRAPHQL_PROFILE = "default"


def _is_idempotent_graphql_document(query: str) -> bool:
    document = parse(query)

    has_operation = False
    for definition in document.definitions:
        if not isinstance(definition, OperationDefinitionNode):
            continue
        has_operation = True
        if definition.operation != OperationType.QUERY:
            return False
    return has_operation


async def execute_graphql(
    operation_name: str,
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    tool_name: str = "",
    profile: str | None = None,
    prefer_internal_auth: bool = False,
    timeout: float = 30.0,
    max_attempts: int | None = None,
    idempotent: bool | None = None,
) -> dict[str, Any]:
    """
    Execute a GraphQL query/mutation with standard client setup.

    Args:
        operation_name: The GraphQL operation name (e.g., "FetchEmails")
        query: The GraphQL query/mutation string
        variables: Optional variables dict for the query
        tool_name: Tool name for error reporting
        profile: Optional GraphQL profile to use (defaults to "default")
        idempotent: When set, overrides document-derived idempotency. Use for
            mutations that are safe to retry (e.g. requestKey-backed creates).

    Returns:
        The GraphQL response data

    Raises:
        ToolError: If the GraphQL client is not available
    """
    from framework.evals.graphql_bridge import maybe_serve_fixture_graphql_for_live_tool

    fixture_response = await maybe_serve_fixture_graphql_for_live_tool(
        operation_name,
        variables,
        tool_name=tool_name,
    )
    if fixture_response is not None:
        return fixture_response

    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name=tool_name)

    bearer_token = get_bearer_token()
    resolved_idempotent = _is_idempotent_graphql_document(query) if idempotent is None else bool(idempotent)
    return await client.execute(
        operation_name,
        query,
        variables,
        profile=profile or DEFAULT_GRAPHQL_PROFILE,
        bearer_token_override=bearer_token,
        prefer_internal_auth=prefer_internal_auth,
        timeout=timeout,
        max_attempts=max_attempts,
        idempotent=resolved_idempotent,
    )


def extract_graphql_payload(
    response: dict[str, Any],
    key: str,
    *,
    tool_name: str,
) -> Any:
    """Extract a required key from a GraphQL response.

    ``execute_graphql`` unwraps the ``{"data": {...}}`` envelope before
    returning, so callers always receive the inner result dict — no second
    nested ``data`` to fall through to.

    Raises ToolError if the key is not found.
    """
    if key in response:
        return response[key]
    raise ToolError(
        f"Missing required GraphQL key `{key}` in {tool_name} response",
        tool_name=tool_name,
    )
