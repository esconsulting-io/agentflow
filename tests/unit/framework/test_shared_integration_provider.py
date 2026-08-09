from __future__ import annotations

import pytest

from framework.context.tool_context import clear_context
from framework.extensions import register_shared_integration_provider
from framework.integrations import shared_provider
from framework.integrations.shared_actions import execute_shared_integration_action
from framework.integrations.shared_grants import (
    SharedIntegrationGrantRequirement,
    resolve_shared_integration_grants,
)
from framework.integrations.shared_provider import (
    DuplicateSharedIntegrationProviderError,
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    SharedIntegrationProviderRegistry,
    SharedIntegrationProviderUnavailableError,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = pytest.mark.unit


class _Provider:
    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
        return SharedIntegrationActionResult(
            ok=True,
            data={"action": request.action},
            owner_platform="owner",
            error=None,
            reason_code=None,
        )

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
        return SharedIntegrationGrantResult(grants=())


def test_provider_registry_rejects_duplicate_and_preserves_first_provider() -> None:
    registry = SharedIntegrationProviderRegistry()
    first = _Provider()
    registry.register(first)

    with pytest.raises(DuplicateSharedIntegrationProviderError, match="already registered"):
        registry.register(_Provider())

    assert registry.require() is first


def test_provider_registry_reports_absent_provider() -> None:
    registry = SharedIntegrationProviderRegistry()

    with pytest.raises(SharedIntegrationProviderUnavailableError, match="no shared integration provider"):
        registry.require()


def test_provider_registry_default_does_not_replace_extension_provider() -> None:
    registry = SharedIntegrationProviderRegistry()
    extension_provider = _Provider()
    registry.register(extension_provider)

    registry.register_default(_Provider())

    assert registry.require() is extension_provider


def test_public_extension_registration_export_registers_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = SharedIntegrationProviderRegistry()
    provider = _Provider()
    monkeypatch.setattr(shared_provider, "shared_integration_provider_registry", registry)

    register_shared_integration_provider(provider)

    assert registry.require() is provider


@pytest.mark.asyncio
async def test_graphql_action_fails_before_remote_io_when_provider_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        shared_provider,
        "shared_integration_provider_registry",
        SharedIntegrationProviderRegistry(),
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("user-1"),
    )
    try:
        with pytest.raises(SharedIntegrationProviderUnavailableError):
            await execute_shared_integration_action(
                provider_id="slack",
                capability="message_send",
                action="slack.messages.send",
                payload={"channel": "C123", "text": "hello"},
                tool_name="send_slack_message",
            )
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_graphql_grants_fail_before_remote_io_when_provider_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        shared_provider,
        "shared_integration_provider_registry",
        SharedIntegrationProviderRegistry(),
    )
    set_full_context_fixture(
        bearer_token="token",
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("user-1"),
    )
    try:
        with pytest.raises(SharedIntegrationProviderUnavailableError):
            await resolve_shared_integration_grants(
                (SharedIntegrationGrantRequirement(provider_id="slack", capabilities=("channels_read",)),)
            )
    finally:
        clear_context()
