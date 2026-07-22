"""Shared integration grant availability client.

This module consumes the cross-platform, non-secret availability contract exposed
by participating platforms.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from framework.context.tool_context import get_bearer_token, get_effective_user_subject, get_tenant_id
from framework.integrations.shared_transport import (
    SHARED_INTEGRATION_REST_AVAILABILITY_PATH,
    RestPostJsonFn,
    SharedIntegrationTransport,
    execute_shared_integration_rest_json,
    resolve_shared_integration_rest_url,
    validate_shared_integration_transport,
)
from framework.utils.graphql_helper import execute_graphql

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


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrantRequirement:
    provider_id: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SharedIntegrationCapabilityGrant:
    capability: str
    available: bool
    reason_code: str | None


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrant:
    provider_id: str
    scope: str
    owner_platform: str
    available: bool
    capabilities: tuple[SharedIntegrationCapabilityGrant, ...]
    grant_ref: str | None
    management_url: str | None
    reason_code: str | None


async def resolve_shared_integration_grants(
    requirements: Iterable[SharedIntegrationGrantRequirement],
    *,
    tenant_id: str | None = None,
    consumer_platform: str = "agentflow",
    consumer_surface: str = "tool_catalog",
    transport: SharedIntegrationTransport = "graphql",
    rest_base_url: str | None = None,
    rest_post_json: RestPostJsonFn | None = None,
) -> tuple[SharedIntegrationGrant, ...]:
    """Resolve non-secret integration availability from a participating platform."""
    validated_requirements = tuple(_validate_requirement(requirement) for requirement in requirements)
    if not validated_requirements:
        return ()

    user_subject = get_effective_user_subject()
    if user_subject is None or (transport == "rest" and get_bearer_token() is None):
        return ()

    effective_tenant_id = tenant_id if tenant_id is not None else get_tenant_id()
    input_payload: dict[str, Any] = {
        "requirements": [
            {"providerId": requirement.provider_id, "capabilities": list(requirement.capabilities)}
            for requirement in validated_requirements
        ],
        "consumer": {
            "platform": consumer_platform,
            "surface": consumer_surface,
        },
    }
    subject = {
        key: value
        for key, value in (
            ("tenantId", effective_tenant_id),
            ("userId", user_subject),
        )
        if value
    }
    if subject:
        input_payload["subject"] = subject

    data = await _execute_shared_grant_availability(
        input_payload,
        transport=transport,
        rest_base_url=rest_base_url,
        rest_post_json=rest_post_json,
    )

    payload = data.get("integrationGrantAvailability")
    if transport == "rest":
        payload = data
    if not isinstance(payload, dict):
        raise ValueError("shared integration grant response must be an object")
    grants = payload.get("grants")
    if not isinstance(grants, list):
        raise ValueError("shared integration grant response grants must be a list")

    return tuple(_parse_grant(raw_grant) for raw_grant in grants)


async def _execute_shared_grant_availability(
    input_payload: dict[str, Any],
    *,
    transport: SharedIntegrationTransport,
    rest_base_url: str | None,
    rest_post_json: RestPostJsonFn | None,
) -> dict[str, Any]:
    transport = validate_shared_integration_transport(transport)
    if transport == "graphql":
        return await execute_graphql(
            "IntegrationGrantAvailability",
            INTEGRATION_GRANT_AVAILABILITY_QUERY,
            {"input": input_payload},
            tool_name="integration_availability",
            timeout=5.0,
            max_attempts=1,
        )

    rest_url = resolve_shared_integration_rest_url(
        rest_base_url,
        SHARED_INTEGRATION_REST_AVAILABILITY_PATH,
        tool_name="integration_availability",
    )
    return await execute_shared_integration_rest_json(
        url=rest_url,
        payload=input_payload,
        tool_name="integration_availability",
        timeout=5.0,
        rest_post_json=rest_post_json,
    )


def _validate_requirement(requirement: SharedIntegrationGrantRequirement) -> SharedIntegrationGrantRequirement:
    if not isinstance(requirement.provider_id, str) or not requirement.provider_id.strip():
        raise ValueError("shared integration grant provider_id must be a non-empty string")
    if requirement.provider_id != requirement.provider_id.strip():
        raise ValueError("shared integration grant provider_id must not contain surrounding whitespace")

    capabilities = tuple(requirement.capabilities)
    if not capabilities:
        raise ValueError("shared integration grant capabilities must not be empty")
    for capability in capabilities:
        if not isinstance(capability, str) or not capability.strip():
            raise ValueError("shared integration grant capability must be a non-empty string")
        if capability != capability.strip():
            raise ValueError("shared integration grant capability must not contain surrounding whitespace")

    return SharedIntegrationGrantRequirement(provider_id=requirement.provider_id, capabilities=capabilities)


def _parse_grant(raw_grant: Any) -> SharedIntegrationGrant:
    if not isinstance(raw_grant, dict):
        raise ValueError("shared integration grant must be an object")

    capabilities_raw = raw_grant.get("capabilities")
    if not isinstance(capabilities_raw, list):
        raise ValueError("shared integration grant capabilities must be a list")

    return SharedIntegrationGrant(
        provider_id=_required_string_field(raw_grant, "providerId"),
        scope=_required_string_field(raw_grant, "scope"),
        owner_platform=_required_string_field(raw_grant, "ownerPlatform"),
        available=_boolean_field(raw_grant, "available"),
        capabilities=tuple(_parse_capability(raw_capability) for raw_capability in capabilities_raw),
        grant_ref=_optional_string_field(raw_grant, "grantRef"),
        management_url=_optional_string_field(raw_grant, "managementUrl"),
        reason_code=_optional_string_field(raw_grant, "reasonCode"),
    )


def _parse_capability(raw_capability: Any) -> SharedIntegrationCapabilityGrant:
    if not isinstance(raw_capability, dict):
        raise ValueError("shared integration capability grant must be an object")
    return SharedIntegrationCapabilityGrant(
        capability=_required_string_field(raw_capability, "capability"),
        available=_boolean_field(raw_capability, "available"),
        reason_code=_optional_string_field(raw_capability, "reasonCode"),
    )


def _required_string_field(payload: dict[str, Any], field_name: str) -> str:
    value = _optional_string_field(payload, field_name)
    if value is None:
        raise ValueError(f"shared integration grant {field_name} must be a non-empty string")
    return value


def _optional_string_field(payload: dict[str, Any], field_name: str) -> str | None:
    value = payload.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"shared integration grant {field_name} must be an exact non-empty string")
    return value


def _boolean_field(payload: dict[str, Any], field_name: str) -> bool:
    value = payload.get(field_name)
    if not isinstance(value, bool):
        raise ValueError(f"shared integration grant {field_name} must be a boolean")
    return value
