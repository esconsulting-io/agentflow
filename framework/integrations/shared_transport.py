"""Transport helpers for shared integration contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast
from urllib.parse import urljoin

import httpx

from framework.context.tool_context import get_bearer_token
from framework.exceptions import ToolError
from framework.security.redaction import redact_text

SharedIntegrationTransport = Literal["graphql", "rest"]
RestPostJsonFn = Callable[..., Awaitable[dict[str, Any]]]

SHARED_INTEGRATION_REST_AVAILABILITY_PATH = "/api/v1/integrations/grants/availability"
SHARED_INTEGRATION_REST_ACTION_PATH = "/api/v1/integrations/actions/execute"


def validate_shared_integration_transport(transport: str) -> SharedIntegrationTransport:
    if transport not in {"graphql", "rest"}:
        raise ValueError("shared integration transport must be 'graphql' or 'rest'")
    return cast(SharedIntegrationTransport, transport)


def resolve_shared_integration_rest_url(base_url: str | None, path: str, *, tool_name: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ToolError(
            "Shared integration REST base URL is required",
            tool_name=tool_name,
            error_type="INTEGRATION_REST_BASE_URL_REQUIRED",
        )
    return urljoin(f"{base_url.strip().rstrip('/')}/", path.lstrip("/"))


async def execute_shared_integration_rest_json(
    *,
    url: str,
    payload: dict[str, Any],
    tool_name: str,
    timeout: float,
    rest_post_json: RestPostJsonFn | None = None,
) -> dict[str, Any]:
    """POST a shared integration REST request and return its JSON object payload."""
    from framework.evals.context import guard_business_egress

    guard_business_egress(boundary="shared_integration_rest", operation=url)
    if rest_post_json is not None:
        return await rest_post_json(
            url=url,
            payload=payload,
            bearer_token=get_bearer_token(),
            tool_name=tool_name,
            timeout=timeout,
        )

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    bearer_token = get_bearer_token()
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise ToolError(
            f"Shared integration REST request failed: {redact_text(str(exc), max_chars=500)}",
            tool_name=tool_name,
            error_type="INTEGRATION_REST_REQUEST_FAILED",
        ) from exc

    if response.status_code in {404, 405}:
        raise ToolError(
            "Shared integration REST endpoint unavailable",
            tool_name=tool_name,
            details={"status_code": response.status_code},
            error_type="INTEGRATION_REST_ENDPOINT_MISSING",
        )
    if response.is_error:
        raise ToolError(
            f"Shared integration REST request failed with HTTP {response.status_code}",
            tool_name=tool_name,
            details={"status_code": response.status_code},
            error_type="INTEGRATION_REST_HTTP_ERROR",
        )

    try:
        parsed = response.json()
    except ValueError as exc:
        raise ToolError(
            "Shared integration REST response is not valid JSON",
            tool_name=tool_name,
            error_type="INTEGRATION_REST_MALFORMED_RESPONSE",
        ) from exc

    if not isinstance(parsed, dict):
        raise ToolError(
            "Shared integration REST response must be a JSON object",
            tool_name=tool_name,
            error_type="INTEGRATION_REST_MALFORMED_RESPONSE",
        )

    return parsed
