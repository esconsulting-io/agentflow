from __future__ import annotations

from typing import Any

import pytest

from framework.context.tool_context import clear_context
from framework.integrations.shared_grants import (
    SharedIntegrationGrantRequirement,
    resolve_shared_integration_grants,
)
from framework.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationCapabilityGrant,
    SharedIntegrationConsumer,
    SharedIntegrationGrant,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    SharedIntegrationSubject,
    shared_integration_provider_registry,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _Provider:
    def __init__(self) -> None:
        self.grant_requests: list[SharedIntegrationGrantRequest] = []
        self.grant_error: Exception | None = None

    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
        raise NotImplementedError("grant tests do not execute shared actions")

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
        self.grant_requests.append(request)
        if self.grant_error is not None:
            raise self.grant_error
        return SharedIntegrationGrantResult(
            grants=(
                SharedIntegrationGrant(
                    provider_id="slack",
                    scope="user",
                    owner_platform="customer-platform",
                    available=True,
                    capabilities=(
                        SharedIntegrationCapabilityGrant(
                            capability="channels_read",
                            available=True,
                            reason_code=None,
                        ),
                        SharedIntegrationCapabilityGrant(
                            capability="message_send",
                            available=True,
                            reason_code=None,
                        ),
                    ),
                    grant_ref="customer-platform:integration:123",
                    management_url=None,
                    reason_code=None,
                ),
            )
        )


@pytest.fixture(autouse=True)
def shared_provider() -> _Provider:
    snapshot = shared_integration_provider_registry.snapshot()
    provider = _Provider()
    shared_integration_provider_registry.restore(provider)
    try:
        yield provider
    finally:
        shared_integration_provider_registry.restore(snapshot)


async def test_resolve_shared_integration_grants_calls_provider_once(shared_provider: _Provider) -> None:
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    try:
        grants = await resolve_shared_integration_grants(
            (
                SharedIntegrationGrantRequirement(
                    provider_id="slack",
                    capabilities=("channels_read", "message_send"),
                ),
            ),
            consumer_surface="slack_tool_catalog",
        )
    finally:
        clear_context()

    assert shared_provider.grant_requests == [
        SharedIntegrationGrantRequest(
            requirements=(
                SharedIntegrationGrantRequirement(
                    provider_id="slack",
                    capabilities=("channels_read", "message_send"),
                ),
            ),
            consumer=SharedIntegrationConsumer(platform="agentflow", surface="slack_tool_catalog"),
            subject=SharedIntegrationSubject(tenant_id="tenant-a", user_id="user-1"),
        )
    ]
    assert grants[0].provider_id == "slack"
    assert grants[0].owner_platform == "customer-platform"
    assert grants[0].available is True
    assert grants[0].grant_ref == "customer-platform:integration:123"
    assert grants[0].capabilities[0].capability == "channels_read"


async def test_resolve_shared_integration_grants_calls_rest_contract() -> None:
    captured: dict[str, Any] = {}

    async def fake_rest_post_json(**kwargs):
        captured.update(kwargs)
        return {
            "grants": [
                {
                    "providerId": "slack",
                    "scope": "bot",
                    "ownerPlatform": "other-platform",
                    "available": True,
                    "grantRef": "other-platform:integration:123",
                    "managementUrl": "https://platform.example/integrations/slack",
                    "reasonCode": None,
                    "capabilities": [
                        {"capability": "channels_read", "available": True, "reasonCode": None},
                    ],
                }
            ]
        }

    set_full_context_fixture(bearer_token="token", tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    try:
        grants = await resolve_shared_integration_grants(
            (
                SharedIntegrationGrantRequirement(
                    provider_id="slack",
                    capabilities=("channels_read",),
                ),
            ),
            consumer_surface="slack_tool_catalog",
            transport="rest",
            rest_base_url="https://platform.example",
            rest_post_json=fake_rest_post_json,
        )
    finally:
        clear_context()

    assert captured == {
        "url": "https://platform.example/api/v1/integrations/grants/availability",
        "payload": {
            "requirements": [
                {"providerId": "slack", "capabilities": ["channels_read"]},
            ],
            "consumer": {"platform": "agentflow", "surface": "slack_tool_catalog"},
            "subject": {"tenantId": "tenant-a", "userId": "user-1"},
        },
        "bearer_token": "token",
        "tool_name": "integration_availability",
        "timeout": 5.0,
    }
    assert grants[0].provider_id == "slack"
    assert grants[0].scope == "bot"
    assert grants[0].owner_platform == "other-platform"
    assert grants[0].management_url == "https://platform.example/integrations/slack"


async def test_resolve_shared_integration_grants_skips_without_verified_human_identity(
    shared_provider: _Provider,
) -> None:
    clear_context()

    grants = await resolve_shared_integration_grants(
        (
            SharedIntegrationGrantRequirement(
                provider_id="slack",
                capabilities=("channels_read",),
            ),
        ),
        tenant_id="tenant-a",
    )

    assert grants == ()
    assert shared_provider.grant_requests == []


async def test_resolve_shared_integration_grants_propagates_lookup_error(
    shared_provider: _Provider,
) -> None:
    shared_provider.grant_error = RuntimeError("upstream unavailable")
    set_full_context_fixture(bearer_token="token", tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    try:
        with pytest.raises(RuntimeError, match="upstream unavailable"):
            await resolve_shared_integration_grants(
                (
                    SharedIntegrationGrantRequirement(
                        provider_id="slack",
                        capabilities=("channels_read",),
                    ),
                )
            )
    finally:
        clear_context()

    assert len(shared_provider.grant_requests) == 1
