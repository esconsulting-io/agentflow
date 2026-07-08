"""Shared integration action execution client.

Participating platforms expose this non-secret execution contract so AgentFlow
can delegate an action to the platform that owns a user's grant. Callers can
provide a legacy fallback while endpoints roll out across platforms.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from framework.context.tool_context import get_tenant_id, get_user_id
from framework.exceptions import ToolError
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
    graphql_execute: GraphQLExecuteFn = execute_graphql,
    fallback_execute: FallbackExecuteFn | None = None,
) -> dict[str, Any]:
    """Execute a shared integration action and return the action data payload."""
    provider_id = _normalize_text(provider_id, "provider_id")
    capability = _normalize_text(capability, "capability")
    action = _normalize_text(action, "action")
    if not isinstance(payload, dict):
        raise ToolError("Shared integration action payload must be an object", tool_name=tool_name)

    input_payload: dict[str, Any] = {
        "providerId": provider_id,
        "capability": capability,
        "action": action,
        "payload": payload,
        "consumer": {
            "platform": "agentflow",
            "surface": "tool_runtime",
        },
    }
    subject = {
        key: value
        for key, value in (
            ("tenantId", get_tenant_id()),
            ("userId", get_user_id()),
        )
        if value
    }
    if subject:
        input_payload["subject"] = subject

    try:
        data = await graphql_execute(
            "IntegrationActionExecute",
            INTEGRATION_ACTION_EXECUTE_MUTATION,
            {"input": input_payload},
            tool_name=tool_name,
            timeout=30.0,
            max_attempts=1,
        )
    except ToolError as exc:
        if fallback_execute is not None and _is_missing_shared_action_endpoint_error(exc):
            logger.warning(
                "Shared integration action endpoint unavailable; falling back to legacy GraphQL",
                event="integration_actions.shared_endpoint_missing",
                data={
                    "provider_id": provider_id,
                    "capability": capability,
                    "action": action,
                    "error_type": exc.error_type,
                },
                tool=tool_name,
            )
            return await fallback_execute()
        raise

    action_payload = data.get("integrationActionExecute")
    if not isinstance(action_payload, dict):
        raise ToolError(
            "Shared integration action response is malformed",
            tool_name=tool_name,
            error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
        )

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


def _normalize_text(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{field_name} is required for shared integration action")
    return value.strip()


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _is_missing_shared_action_endpoint_error(exc: ToolError) -> bool:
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
