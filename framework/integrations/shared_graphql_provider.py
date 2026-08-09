"""Built-in GraphQL implementation of the shared integration provider."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from framework.exceptions import ToolError
from framework.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    parse_shared_integration_grant_result,
    shared_integration_provider_registry,
)
from framework.utils.graphql_helper import execute_graphql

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

INTEGRATION_GRANT_AVAILABILITY_QUERY = """
query IntegrationGrantAvailability($input: IntegrationGrantAvailabilityInput!) {
  integrationGrantAvailability(input: $input) {
    grants {
      providerId
      scope
      ownerPlatform
      available
      grantRef
      managementUrl
      reasonCode
      capabilities {
        capability
        available
        reasonCode
      }
    }
  }
}
"""

GraphQLExecuteFn = Callable[..., Awaitable[dict[str, Any]]]


class GraphQLSharedIntegrationProvider:
    """Execute both shared contracts through the current GraphQL client."""

    def __init__(self, graphql_execute: GraphQLExecuteFn | None = None) -> None:
        self._graphql_execute = graphql_execute

    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
        graphql_execute = self._graphql_execute or execute_graphql
        data = await graphql_execute(
            "IntegrationActionExecute",
            INTEGRATION_ACTION_EXECUTE_MUTATION,
            {"input": _action_input(request)},
            tool_name=request.tool_name,
            timeout=30.0,
            max_attempts=1,
        )
        action_payload = data.get("integrationActionExecute")
        if not isinstance(action_payload, dict):
            raise ToolError(
                "Shared integration action response is malformed",
                tool_name=request.tool_name,
                error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
            )

        ok = action_payload.get("ok") is True
        result_data = action_payload.get("data")
        if ok and not isinstance(result_data, dict):
            raise ToolError(
                "Shared integration action data is malformed",
                tool_name=request.tool_name,
                error_type="INTEGRATION_ACTION_MALFORMED_RESPONSE",
            )
        return SharedIntegrationActionResult(
            ok=ok,
            data=result_data if isinstance(result_data, dict) else None,
            owner_platform=_optional_action_text(action_payload.get("ownerPlatform")),
            error=_optional_error(action_payload.get("error")),
            reason_code=_optional_action_text(action_payload.get("reasonCode")),
        )

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
        graphql_execute = self._graphql_execute or execute_graphql
        data = await graphql_execute(
            "IntegrationGrantAvailability",
            INTEGRATION_GRANT_AVAILABILITY_QUERY,
            {"input": _grant_input(request)},
            tool_name="integration_availability",
            timeout=5.0,
            max_attempts=1,
        )
        payload = data.get("integrationGrantAvailability")
        return parse_shared_integration_grant_result(payload)


graphql_shared_integration_provider = GraphQLSharedIntegrationProvider()


def register_default_shared_integration_provider() -> None:
    """Register the current built-in transport once during startup composition."""
    shared_integration_provider_registry.register_default(graphql_shared_integration_provider)


def _action_input(request: SharedIntegrationActionRequest) -> dict[str, Any]:
    return {
        "providerId": request.provider_id,
        "capability": request.capability,
        "action": request.action,
        "payload": request.payload,
        "consumer": {
            "platform": request.consumer.platform,
            "surface": request.consumer.surface,
        },
        "subject": _subject_input(request.subject.tenant_id, request.subject.user_id),
    }


def _grant_input(request: SharedIntegrationGrantRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "requirements": [
            {"providerId": requirement.provider_id, "capabilities": list(requirement.capabilities)}
            for requirement in request.requirements
        ],
        "consumer": {
            "platform": request.consumer.platform,
            "surface": request.consumer.surface,
        },
    }
    subject = _subject_input(request.subject.tenant_id, request.subject.user_id)
    if subject:
        payload["subject"] = subject
    return payload


def _subject_input(tenant_id: str | None, user_id: str) -> dict[str, str]:
    return {
        key: value
        for key, value in (
            ("tenantId", tenant_id),
            ("userId", user_id),
        )
        if value
    }


def _optional_error(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _optional_action_text(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


__all__ = [
    "GraphQLExecuteFn",
    "GraphQLSharedIntegrationProvider",
    "graphql_shared_integration_provider",
    "register_default_shared_integration_provider",
]
