from __future__ import annotations

from typing import Any

import pytest

from framework.context.tool_context import clear_context, set_full_context
from framework.integrations import shared_grants
from framework.integrations.shared_grants import (
    SharedIntegrationGrantRequirement,
    resolve_shared_integration_grants,
)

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

    monkeypatch.setattr(shared_grants, "execute_graphql", fake_execute_graphql)
    set_full_context(bearer_token="token", tenant_id="tenant-a", user_id="user-1")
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


async def test_resolve_shared_integration_grants_skips_without_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not be called without a user bearer token")

    monkeypatch.setattr(shared_grants, "execute_graphql", fail_execute_graphql)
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


async def test_resolve_shared_integration_grants_fails_open_on_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_execute_graphql(*_args, **_kwargs):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr(shared_grants, "execute_graphql", fail_execute_graphql)
    set_full_context(bearer_token="token", tenant_id="tenant-a", user_id="user-1")
    try:
        grants = await resolve_shared_integration_grants(
            (
                SharedIntegrationGrantRequirement(
                    provider_id="slack",
                    capabilities=("channels_read",),
                ),
            )
        )
    finally:
        clear_context()

    assert grants == ()
