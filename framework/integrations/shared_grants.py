"""Shared integration grant availability client.

This module consumes the cross-platform, non-secret availability contract exposed
by participating platforms. It deliberately returns an empty result on lookup
failures so deploy order or a missing participant endpoint never breaks native
AgentFlow integration availability.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from framework.context.tool_context import get_bearer_token, get_tenant_id, get_user_id
from framework.integrations.shared_transport import (
    SHARED_INTEGRATION_REST_AVAILABILITY_PATH,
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
    user_id: str | None = None,
    consumer_platform: str = "agentflow",
    consumer_surface: str = "tool_catalog",
    transport: SharedIntegrationTransport = "graphql",
    rest_base_url: str | None = None,
    rest_post_json: RestPostJsonFn | None = None,
) -> tuple[SharedIntegrationGrant, ...]:
    """Resolve non-secret integration availability from a participating platform."""
    normalized_requirements = tuple(_normalize_requirement(requirement) for requirement in requirements)
    if not normalized_requirements:
        return ()

    if get_bearer_token() is None:
        return ()

    effective_tenant_id = tenant_id if tenant_id is not None else get_tenant_id()
    effective_user_id = user_id if user_id is not None else get_user_id()
    input_payload: dict[str, Any] = {
        "requirements": [
            {"providerId": requirement.provider_id, "capabilities": list(requirement.capabilities)}
            for requirement in normalized_requirements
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
            ("userId", effective_user_id),
        )
        if value
    }
    if subject:
        input_payload["subject"] = subject

    try:
        data = await _execute_shared_grant_availability(
            input_payload,
            transport=transport,
            rest_base_url=rest_base_url,
            rest_post_json=rest_post_json,
        )
    except Exception as exc:  # noqa: BLE001 - shared availability is optional and must not break local gates.
        reason = redact_text(str(exc), max_chars=500) or "shared integration grant lookup failed"
        logger.warning(
            f"Shared integration grant lookup failed: {reason}",
            event="integration_grants.shared_lookup_failed",
            data={"error_type": type(exc).__name__},
        )
        return ()

    payload = data.get("integrationGrantAvailability")
    if transport == "rest":
        payload = data
    if not isinstance(payload, dict):
        return ()
    grants = payload.get("grants")
    if not isinstance(grants, list):
        return ()

    return tuple(grant for raw_grant in grants if (grant := _parse_grant(raw_grant)) is not None)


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


def _normalize_requirement(requirement: SharedIntegrationGrantRequirement) -> SharedIntegrationGrantRequirement:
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


def _parse_grant(raw_grant: Any) -> SharedIntegrationGrant | None:
    if not isinstance(raw_grant, dict):
        return None
    provider_id = _string_field(raw_grant, "providerId")
    scope = _string_field(raw_grant, "scope")
    owner_platform = _string_field(raw_grant, "ownerPlatform")
    if not provider_id or not scope or not owner_platform:
        return None

    capabilities_raw = raw_grant.get("capabilities")
    if not isinstance(capabilities_raw, list):
        return None
    capabilities = tuple(
        capability for raw_capability in capabilities_raw if (capability := _parse_capability(raw_capability))
    )

    return SharedIntegrationGrant(
        provider_id=provider_id,
        scope=scope,
        owner_platform=owner_platform,
        available=raw_grant.get("available") is True,
        capabilities=capabilities,
        grant_ref=_string_field(raw_grant, "grantRef"),
        management_url=_string_field(raw_grant, "managementUrl"),
        reason_code=_string_field(raw_grant, "reasonCode"),
    )


def _parse_capability(raw_capability: Any) -> SharedIntegrationCapabilityGrant | None:
    if not isinstance(raw_capability, dict):
        return None
    capability = _string_field(raw_capability, "capability")
    if not capability:
        return None
    return SharedIntegrationCapabilityGrant(
        capability=capability,
        available=raw_capability.get("available") is True,
        reason_code=_string_field(raw_capability, "reasonCode"),
    )


def _string_field(payload: dict[str, Any], field_name: str) -> str | None:
    value = payload.get(field_name)
    if isinstance(value, str) and value:
        return value
    return None
