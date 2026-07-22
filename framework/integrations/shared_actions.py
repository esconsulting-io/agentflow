"""Shared integration action execution client.

Participating platforms expose this non-secret execution contract so AgentFlow
can delegate an action to the platform that owns a user's grant. Callers can
provide a legacy fallback while endpoints roll out across platforms.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from framework.context.tool_context import get_effective_user_subject, get_tenant_id
from framework.exceptions import ToolError
from framework.integrations.shared_transport import (
    SHARED_INTEGRATION_REST_ACTION_PATH,
    RestPostJsonFn,
    SharedIntegrationTransport,
    execute_shared_integration_rest_json,
    resolve_shared_integration_rest_url,
    validate_shared_integration_transport,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

INTEGRATION_ACTION_EXECUTE_MUTATION = """
mutation IntegrationActionExecute($input: IntegrationActionExecuteInput!) {
  integrationActionExecute(input: $input) {
    providerId
    action
    ownerPlatform
    ok
    data
    error
    reasonCode
  }
}
"""

GraphQLExecuteFn = Callable[..., Awaitable[dict[str, Any]]]
FallbackExecuteFn = Callable[[], Awaitable[dict[str, Any]]]


async def execute_shared_integration_action(
    *,
    provider_id: str,
    capability: str,
    action: str,
    payload: dict[str, Any],
    tool_name: str,
    transport: SharedIntegrationTransport = "graphql",
    rest_base_url: str | None = None,
    graphql_execute: GraphQLExecuteFn = execute_graphql,
    rest_post_json: RestPostJsonFn | None = None,
    fallback_execute: FallbackExecuteFn | None = None,
) -> dict[str, Any]:
    """Execute a shared integration action and return the action data payload."""
    provider_id = _validate_text(provider_id, "provider_id")
    capability = _validate_text(capability, "capability")
    action = _validate_text(action, "action")
    if not isinstance(payload, dict):
        raise ToolError("Shared integration action payload must be an object", tool_name=tool_name)

    user_subject = get_effective_user_subject()
    if user_subject is None:
        raise ToolError(
            "Shared integration actions require an authenticated human principal",
            tool_name=tool_name,
            error_type="INTEGRATION_ACTION_HUMAN_PRINCIPAL_REQUIRED",
        )

    input_payload: dict[str, Any] = {
        "providerId": provider_id,
        "capability": capability,
        "action": action,
        "payload": payload,
        "consumer": {
            "platform": "agentflow",
            "surface": "tool_runtime",
        },
        "subject": {
            key: value
            for key, value in (
                ("tenantId", get_tenant_id()),
                ("userId", user_subject),
            )
            if value
        },
    }

    try:
        action_payload = await _execute_shared_action_contract(
            input_payload,
            transport=transport,
            rest_base_url=rest_base_url,
            graphql_execute=graphql_execute,
            rest_post_json=rest_post_json,
            tool_name=tool_name,
        )
    except ToolError as exc:
        if fallback_execute is not None and _is_missing_shared_action_endpoint_error(exc, transport=transport):
            logger.warning(
                "Shared integration action endpoint unavailable; falling back to legacy execution",
                event="integration_actions.shared_endpoint_missing",
                data={
                    "provider_id": provider_id,
                    "capability": capability,
                    "action": action,
                    "transport": transport,
                    "error_type": exc.error_type,
                },
                tool=tool_name,
            )
            return await fallback_execute()
        raise

    if action_payload.get("ok") is not True:
        reason_code = _optional_text(action_payload.get("reasonCode"))
        error_message = redact_text(str(action_payload.get("error") or reason_code or "unknown error"), max_chars=500)
        raise ToolError(
            f"Shared integration action failed: {error_message}",
            tool_name=tool_name,
            details={
                "provider_id": provider_id,
                "capability": capability,
                "action": action,
                "reason_code": reason_code,
                "owner_platform": _optional_text(action_payload.get("ownerPlatform")),
            },
            error_type="INTEGRATION_ACTION_FAILED",
        )

    result_data = action_payload.get("data")
    if not isinstance(result_data, dict):
        raise ToolError(
            "Shared integration action data is malformed",
            tool_name=tool_name,
            error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
        )

    return result_data


async def _execute_shared_action_contract(
    input_payload: dict[str, Any],
    *,
    transport: SharedIntegrationTransport,
    rest_base_url: str | None,
    graphql_execute: GraphQLExecuteFn,
    rest_post_json: RestPostJsonFn | None,
    tool_name: str,
) -> dict[str, Any]:
    transport = validate_shared_integration_transport(transport)
    if transport == "graphql":
        data = await graphql_execute(
            "IntegrationActionExecute",
            INTEGRATION_ACTION_EXECUTE_MUTATION,
            {"input": input_payload},
            tool_name=tool_name,
            timeout=30.0,
            max_attempts=1,
        )
        action_payload = data.get("integrationActionExecute")
    else:
        rest_url = resolve_shared_integration_rest_url(
            rest_base_url,
            SHARED_INTEGRATION_REST_ACTION_PATH,
            tool_name=tool_name,
        )
        action_payload = await execute_shared_integration_rest_json(
            url=rest_url,
            payload=input_payload,
            tool_name=tool_name,
            timeout=30.0,
            rest_post_json=rest_post_json,
        )

    if not isinstance(action_payload, dict):
        raise ToolError(
            "Shared integration action response is malformed",
            tool_name=tool_name,
            error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
        )
    return action_payload


def _validate_text(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError(f"{field_name} is required for shared integration action")
    return value


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _is_missing_shared_action_endpoint_error(exc: ToolError, *, transport: SharedIntegrationTransport) -> bool:
    if transport == "rest":
        return exc.error_type == "INTEGRATION_REST_ENDPOINT_MISSING"

    searchable_parts = [exc.message, str(exc.details)]
    text = " ".join(part for part in searchable_parts if part).lower()
    if "integrationaction" not in text and "integration action" not in text:
        return False
    return any(
        marker in text
        for marker in (
            "cannot query field",
            "unknown type",
            "unknown argument",
            'field "integrationactionexecute"',
        )
    )
