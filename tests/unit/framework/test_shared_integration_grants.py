from __future__ import annotations

from typing import Any

import pytest

from framework.context.tool_context import clear_context
from framework.integrations import shared_graphql_provider
from framework.integrations.shared_grants import (
    SharedIntegrationGrantRequirement,
    resolve_shared_integration_grants,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_resolve_shared_integration_grants_calls_graphql_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):  # noqa: ARG001
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {
            "integrationGrantAvailability": {
                "grants": [
                    {
                        "providerId": "slack",
                        "scope": "user",
                        "ownerPlatform": "syncly",
                        "available": True,
                        "grantRef": "syncly:integration:123",
                        "managementUrl": None,
                        "reasonCode": None,
                        "capabilities": [
                            {"capability": "channels_read", "available": True, "reasonCode": None},
                            {"capability": "message_send", "available": True, "reasonCode": None},
                        ],
                    }
                ]
            }
        }

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fake_execute_graphql)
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

    assert captured["operation_name"] == "IntegrationGrantAvailability"
    assert captured["variables"] == {
        "input": {
            "requirements": [
                {"providerId": "slack", "capabilities": ["channels_read", "message_send"]},
            ],
            "consumer": {"platform": "agentflow", "surface": "slack_tool_catalog"},
            "subject": {"tenantId": "tenant-a", "userId": "user-1"},
        }
    }
    assert captured["kwargs"]["tool_name"] == "integration_availability"
    assert grants[0].provider_id == "slack"
    assert grants[0].owner_platform == "syncly"
    assert grants[0].available is True
    assert grants[0].grant_ref == "syncly:integration:123"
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not be called without a user bearer token")

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fail_execute_graphql)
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


async def test_resolve_shared_integration_grants_propagates_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_execute_graphql(*_args, **_kwargs):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fail_execute_graphql)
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
