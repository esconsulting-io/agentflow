"""Shared integration grant availability client.

Host-backed integrations declare their provider capabilities once at
composition. The first grant lookup in a request resolves every declared
requirement for that requester in one provider call; later lookups in the same
request read that answer. The cache lives in the request-scoped cache and is
keyed by tenant and requester, so it never crosses users or requests.
"""

from __future__ import annotations

import asyncio

from agentflow_core.context.tool_context import get_effective_user_subject, get_tenant_id
from agentflow_core.evals.attempt import verify_eval_attempt
from agentflow_core.evals.context import active_eval_attempt
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.environments import EvalEnvironmentAttemptPhase, EvalEnvironmentError
from agentflow_core.integration_subject import SharedIntegrationSubject
from agentflow_core.integrations.availability_cache import resolve_request_cached_integration_availability
from agentflow_core.integrations.shared_provider import (
    SharedIntegrationCapabilityGrant,
    SharedIntegrationConsumer,
    SharedIntegrationGrant,
    SharedIntegrationGrantReason,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantRequirement,
    require_shared_integration_provider,
    validate_shared_integration_grant_result,
)
from agentflow_core.provider_catalog.grant_requirements import declared_shared_integration_requirements


async def resolve_shared_integration_grant(
    provider_id: str,
    *,
    tenant_id: str | None = None,
) -> SharedIntegrationGrant | None:
    """The requester's host grant for one declared provider, or ``None`` without a human requester.

    Raises when ``provider_id`` was never declared, when no provider is
    registered, or when its answer does not cover the declared requirements.
    """
    requirements = declared_shared_integration_requirements()
    if not any(requirement.provider_id == provider_id for requirement in requirements):
        raise ValueError(f"shared integration provider {provider_id!r} has no declared requirement")

    user_subject = get_effective_user_subject()
    if user_subject is None:
        return None
    effective_tenant_id = tenant_id if tenant_id is not None else get_tenant_id()

    grants = await resolve_request_cached_integration_availability(
        ("shared_integration_grants", effective_tenant_id or "", user_subject),
        lambda: _resolve_declared_grants(requirements, tenant_id=effective_tenant_id, user_subject=user_subject),
    )
    return next(grant for grant in grants if grant.provider_id == provider_id)


async def _resolve_declared_grants(
    requirements: tuple[SharedIntegrationGrantRequirement, ...],
    *,
    tenant_id: str | None,
    user_subject: str,
) -> tuple[SharedIntegrationGrant, ...]:
    await verify_eval_attempt(EvalEnvironmentAttemptPhase.TOOL)
    subject = SharedIntegrationSubject(tenant_id=tenant_id, user_id=user_subject)
    binding = active_eval_attempt()
    if binding is not None:
        resolver = eval_environment_registry.require(binding.request.eval_environment).resolve_metadata_subject
        if resolver is not None:
            async with asyncio.timeout(30):
                subject = await resolver(binding.request, binding.resources)
            if not isinstance(subject, SharedIntegrationSubject) or any(
                not isinstance(value, str) or not value or value != value.strip()
                for value in (subject.tenant_id, subject.user_id)
            ):
                raise EvalEnvironmentError("eval metadata resolver must return an exact tenant and user subject")
    request = SharedIntegrationGrantRequest(
        requirements=requirements,
        consumer=SharedIntegrationConsumer(platform="agentflow", surface="tool_catalog"),
        subject=subject,
    )
    result = await require_shared_integration_provider().resolve_grants(request)
    return validate_shared_integration_grant_result(request, result).grants


__all__ = [
    "SharedIntegrationCapabilityGrant",
    "SharedIntegrationGrant",
    "SharedIntegrationGrantReason",
    "SharedIntegrationGrantRequirement",
    "declared_shared_integration_requirements",
    "resolve_shared_integration_grant",
]
