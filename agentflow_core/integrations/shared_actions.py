"""Shared integration action execution client.

Participating platforms expose this non-secret execution contract so AgentFlow
can delegate an action to the platform that owns a user's grant. The owning
platform runs the provider call with its own credential; no token leaves it.
"""

from __future__ import annotations

from typing import Any

from agentflow_core.context.tool_context import get_effective_user_subject, get_tenant_id
from agentflow_core.exceptions import ToolError
from agentflow_core.integration_subject import SharedIntegrationSubject
from agentflow_core.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationConsumer,
    require_shared_integration_provider,
)
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.validation import is_exact_str


async def execute_shared_integration_action(
    *,
    provider_id: str,
    capability: str,
    action: str,
    payload: dict[str, Any],
    tool_name: str,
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

    request = SharedIntegrationActionRequest(
        provider_id=provider_id,
        capability=capability,
        action=action,
        payload=payload,
        consumer=SharedIntegrationConsumer(platform="agentflow", surface="tool_runtime"),
        subject=SharedIntegrationSubject(tenant_id=get_tenant_id(), user_id=user_subject),
        tool_name=tool_name,
    )

    action_result = await require_shared_integration_provider().execute_action(request)

    if not action_result.ok:
        error_message = redact_text(
            str(action_result.error or action_result.reason_code or "unknown error"),
            max_chars=500,
        )
        raise ToolError(
            f"Shared integration action failed: {error_message}",
            tool_name=tool_name,
            details={
                "provider_id": provider_id,
                "capability": capability,
                "action": action,
                "reason_code": action_result.reason_code,
                "owner_platform": action_result.owner_platform,
            },
            error_type="INTEGRATION_ACTION_FAILED",
        )

    if action_result.data is None:
        raise ToolError(
            "Shared integration action data is malformed",
            tool_name=tool_name,
            error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
        )

    return action_result.data


def _validate_text(value: str, field_name: str) -> str:
    if not is_exact_str(value):
        raise ToolError(f"{field_name} is required for shared integration action")
    return value
