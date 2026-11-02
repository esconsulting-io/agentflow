"""Shared integration grant availability client.

This module consumes the cross-platform, non-secret availability contract exposed
by participating platforms.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from framework.context.tool_context import get_bearer_token, get_effective_user_subject, get_tenant_id
from framework.evals.attempt import verify_eval_attempt
from framework.evals.context import active_eval_attempt
from framework.extensions.eval_environments import (
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentError,
    eval_environment_registry,
)
from framework.integrations.shared_provider import (
    SharedIntegrationCapabilityGrant,
    SharedIntegrationConsumer,
    SharedIntegrationGrant,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantRequirement,
    SharedIntegrationSubject,
    parse_shared_integration_grant_result,
    require_shared_integration_provider,
)
from framework.integrations.shared_transport import (
    SHARED_INTEGRATION_REST_AVAILABILITY_PATH,
    RestPostJsonFn,
    SharedIntegrationTransport,
    execute_shared_integration_rest_json,
    resolve_shared_integration_rest_url,
    validate_shared_integration_transport,
)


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

    await verify_eval_attempt(EvalEnvironmentAttemptPhase.TOOL)
    effective_tenant_id = tenant_id if tenant_id is not None else get_tenant_id()
    subject = SharedIntegrationSubject(tenant_id=effective_tenant_id, user_id=user_subject)
    binding = active_eval_attempt()
    if binding is not None:
        resolver = eval_environment_registry.require(binding.request.eval_environment).resolve_metadata_subject
        if resolver is not None:
            if transport != "graphql":
                raise EvalEnvironmentError("eval metadata subject projection requires the owned GraphQL transport")
            async with asyncio.timeout(30):
                subject = await resolver(binding.request, binding.resources)
            if not isinstance(subject, SharedIntegrationSubject) or any(
                not isinstance(value, str) or not value or value != value.strip()
                for value in (subject.tenant_id, subject.user_id)
            ):
                raise EvalEnvironmentError("eval metadata resolver must return an exact tenant and user subject")
    request = SharedIntegrationGrantRequest(
        requirements=validated_requirements,
        consumer=SharedIntegrationConsumer(platform=consumer_platform, surface=consumer_surface),
        subject=subject,
    )

    transport = validate_shared_integration_transport(transport)
    if transport == "graphql":
        return (await require_shared_integration_provider().resolve_grants(request)).grants

    rest_url = resolve_shared_integration_rest_url(
        rest_base_url,
        SHARED_INTEGRATION_REST_AVAILABILITY_PATH,
        tool_name="integration_availability",
    )
    payload = await execute_shared_integration_rest_json(
        url=rest_url,
        payload=_grant_request_payload(request),
        tool_name="integration_availability",
        timeout=5.0,
        rest_post_json=rest_post_json,
    )
    return parse_shared_integration_grant_result(payload).grants


def _grant_request_payload(request: SharedIntegrationGrantRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "requirements": [
            {"providerId": requirement.provider_id, "capabilities": list(requirement.capabilities)}
            for requirement in request.requirements
        ],
        "consumer": {"platform": request.consumer.platform, "surface": request.consumer.surface},
    }
    subject = {
        key: value
        for key, value in (
            ("tenantId", request.subject.tenant_id),
            ("userId", request.subject.user_id),
        )
        if value
    }
    if subject:
        payload["subject"] = subject
    return payload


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


__all__ = [
    "SharedIntegrationCapabilityGrant",
    "SharedIntegrationGrant",
    "SharedIntegrationGrantRequirement",
    "resolve_shared_integration_grants",
]
