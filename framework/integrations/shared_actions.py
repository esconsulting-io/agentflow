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
from framework.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationConsumer,
    SharedIntegrationSubject,
    require_shared_integration_provider,
)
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

logger = get_logger()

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

    request = SharedIntegrationActionRequest(
        provider_id=provider_id,
        capability=capability,
        action=action,
        payload=payload,
        consumer=SharedIntegrationConsumer(platform="agentflow", surface="tool_runtime"),
        subject=SharedIntegrationSubject(tenant_id=get_tenant_id(), user_id=user_subject),
        tool_name=tool_name,
    )

    try:
        action_result = await _execute_shared_action_contract(
            request,
            transport=transport,
            rest_base_url=rest_base_url,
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


async def _execute_shared_action_contract(
    request: SharedIntegrationActionRequest,
    *,
    transport: SharedIntegrationTransport,
    rest_base_url: str | None,
    rest_post_json: RestPostJsonFn | None,
    tool_name: str,
) -> SharedIntegrationActionResult:
    transport = validate_shared_integration_transport(transport)
    if transport == "graphql":
        return await require_shared_integration_provider().execute_action(request)

    rest_url = resolve_shared_integration_rest_url(
        rest_base_url,
        SHARED_INTEGRATION_REST_ACTION_PATH,
        tool_name=tool_name,
    )
    action_payload = await execute_shared_integration_rest_json(
        url=rest_url,
        payload=_action_request_payload(request),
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
    ok = action_payload.get("ok") is True
    result_data = action_payload.get("data")
    if ok and not isinstance(result_data, dict):
        raise ToolError(
            "Shared integration action data is malformed",
            tool_name=tool_name,
            error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
        )
    return SharedIntegrationActionResult(
        ok=ok,
        data=result_data if isinstance(result_data, dict) else None,
        owner_platform=_optional_text(action_payload.get("ownerPlatform")),
        error=_optional_text(action_payload.get("error")),
        reason_code=_optional_text(action_payload.get("reasonCode")),
    )


def _action_request_payload(request: SharedIntegrationActionRequest) -> dict[str, Any]:
    return {
        "providerId": request.provider_id,
        "capability": request.capability,
        "action": request.action,
        "payload": request.payload,
        "consumer": {"platform": request.consumer.platform, "surface": request.consumer.surface},
        "subject": {
            key: value
            for key, value in (
                ("tenantId", request.subject.tenant_id),
                ("userId", request.subject.user_id),
            )
            if value
        },
    }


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
