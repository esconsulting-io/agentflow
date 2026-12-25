"""Host grant availability: one batched provider call per requester per request, typed reasons, exact coverage."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from agentflow_core.context.tool_context import clear_context, ensure_request_cache, set_auth_principal
from agentflow_core.integration_subject import SharedIntegrationSubject
from agentflow_core.integrations.shared_grants import resolve_shared_integration_grant
from agentflow_core.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationCapabilityGrant,
    SharedIntegrationGrant,
    SharedIntegrationGrantReason,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantRequirement,
    SharedIntegrationGrantResult,
    parse_shared_integration_grant_result,
    shared_integration_provider_registry,
)
from agentflow_core.provider_catalog.grant_requirements import (
    declared_shared_integration_requirements,
    register_shared_integration_requirement,
    restore_declared_shared_integration_requirements,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

_SLACK = SharedIntegrationGrantRequirement(provider_id="slack", capabilities=("channels_read", "message_search"))
_LINEAR = SharedIntegrationGrantRequirement(provider_id="linear", capabilities=("issues_create",))
_DENIED = {
    "user-1": {("linear", "issues_create"): SharedIntegrationGrantReason.NOT_CONNECTED},
    "user-2": {("slack", "message_search"): SharedIntegrationGrantReason.SCOPE_MISSING},
}


class _HostProvider:
    """A host that answers from its own per-user records and counts round trips."""

    def __init__(self) -> None:
        self.grant_requests: list[SharedIntegrationGrantRequest] = []
        self.omit_capability: str | None = None

    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
        raise AssertionError("grant availability never executes actions")

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
        self.grant_requests.append(request)
        await asyncio.sleep(0)
        denied = _DENIED[request.subject.user_id]
        return SharedIntegrationGrantResult(
            grants=tuple(
                SharedIntegrationGrant(
                    provider_id=requirement.provider_id,
                    scope="user",
                    owner_platform="host",
                    capabilities=tuple(
                        SharedIntegrationCapabilityGrant(
                            capability=capability,
                            reason_code=denied.get((requirement.provider_id, capability)),
                        )
                        for capability in requirement.capabilities
                        if capability != self.omit_capability
                    ),
                    grant_ref=f"host:{request.subject.user_id}:{requirement.provider_id}",
                    management_url="/settings/integrations",
                )
                for requirement in request.requirements
            )
        )


@pytest.fixture
def host() -> Iterator[_HostProvider]:
    declared = declared_shared_integration_requirements()
    restore_declared_shared_integration_requirements(())
    register_shared_integration_requirement(_SLACK)
    register_shared_integration_requirement(_LINEAR)
    snapshot = shared_integration_provider_registry.snapshot()
    provider = _HostProvider()
    shared_integration_provider_registry.restore(provider)
    clear_context()
    try:
        yield provider
    finally:
        clear_context()
        shared_integration_provider_registry.restore(snapshot)
        restore_declared_shared_integration_requirements(declared)


def _start_request(user: str) -> None:
    clear_context()
    set_full_context_fixture(bearer_token="token", tenant_id="tenant-a", user_id=canonical_test_user_id(user))
    ensure_request_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookups", [1, 40])
async def test_one_host_round_trip_answers_every_lookup_in_a_request(host: _HostProvider, lookups: int) -> None:
    """Fails when grant lookups grow host round trips with the number of tools or providers in a turn."""
    _start_request("user-1")

    grants = await asyncio.gather(
        *(resolve_shared_integration_grant(("slack", "linear")[index % 2]) for index in range(lookups))
    )
    await resolve_shared_integration_grant("linear")

    assert host.grant_requests == [
        SharedIntegrationGrantRequest(
            requirements=(_LINEAR, _SLACK),
            consumer=host.grant_requests[0].consumer,
            subject=SharedIntegrationSubject(tenant_id="tenant-a", user_id="user-1"),
        )
    ]
    slack = next(grant for grant in grants if grant is not None and grant.provider_id == "slack")
    assert slack.capability("message_search").available is True
    linear = await resolve_shared_integration_grant("linear")
    assert linear is not None
    assert linear.capability("issues_create").reason_code is SharedIntegrationGrantReason.NOT_CONNECTED


@pytest.mark.asyncio
async def test_answers_are_per_request_and_never_cross_users(host: _HostProvider) -> None:
    """Fails when a cached grant answer outlives its request or is served to a different requester."""
    _start_request("user-1")
    first = await resolve_shared_integration_grant("slack")
    set_auth_principal(
        authenticated_principal_fixture(user_id=canonical_test_user_id("user-2"), tenant_name="tenant-a")
    )
    second = await resolve_shared_integration_grant("slack")
    _start_request("user-1")
    third = await resolve_shared_integration_grant("slack")

    assert [request.subject.user_id for request in host.grant_requests] == ["user-1", "user-2", "user-1"]
    assert first is not None and second is not None and third is not None
    assert first.capability("message_search").reason_code is None
    assert second.capability("message_search").reason_code is SharedIntegrationGrantReason.SCOPE_MISSING
    assert second.grant_ref == "host:user-2:slack"


@pytest.mark.asyncio
async def test_lookup_without_a_human_requester_or_declaration_makes_no_host_call(host: _HostProvider) -> None:
    """Fails when an anonymous lookup reaches the host or an undeclared provider is silently treated as absent."""
    ensure_request_cache()
    assert await resolve_shared_integration_grant("slack") is None

    _start_request("user-1")
    with pytest.raises(ValueError, match="'gmail' has no declared requirement"):
        await resolve_shared_integration_grant("gmail")

    assert host.grant_requests == []


@pytest.mark.asyncio
async def test_host_answer_must_cover_every_declared_capability(host: _HostProvider) -> None:
    """Fails when a host answer that omits a requested capability is accepted as a partial grant."""
    host.omit_capability = "message_search"
    _start_request("user-1")

    with pytest.raises(ValueError, match="exactly the requested providers and capabilities"):
        await resolve_shared_integration_grant("slack")


def test_wire_grants_accept_only_typed_reasons_consistent_with_availability() -> None:
    """Fails when the wire parser accepts an untyped reason or a reason on a granted capability."""

    def payload(capability: dict[str, object]) -> dict[str, object]:
        return {
            "grants": [
                {"providerId": "slack", "scope": "user", "ownerPlatform": "host-app", "capabilities": [capability]}
            ]
        }

    result = parse_shared_integration_grant_result(
        payload({"capability": "message_send", "available": False, "reasonCode": "needs_reauth"})
    )
    assert result.grants[0].capability("message_send").reason_code is SharedIntegrationGrantReason.NEEDS_REAUTH

    with pytest.raises(ValueError, match="'missing_scope' is not a known reason"):
        parse_shared_integration_grant_result(
            payload({"capability": "message_send", "available": False, "reasonCode": "missing_scope"})
        )
    with pytest.raises(ValueError, match="exactly when unavailable"):
        parse_shared_integration_grant_result(
            payload({"capability": "message_send", "available": True, "reasonCode": "needs_reauth"})
        )
    with pytest.raises(ValueError, match="exactly when unavailable"):
        parse_shared_integration_grant_result(payload({"capability": "message_send", "available": False}))
