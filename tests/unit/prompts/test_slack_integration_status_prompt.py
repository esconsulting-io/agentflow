from __future__ import annotations

import asyncio

import pytest

from content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT import render
from framework.prompts.block_registry import PromptBlockEmpty, PromptContext
from framework.tools.integration_dependencies import ToolIntegrationDependencyAvailability


def _availability(
    *,
    available: bool,
    reason_code: str | None,
    reason: str | None = None,
) -> ToolIntegrationDependencyAvailability:
    return ToolIntegrationDependencyAvailability(
        provider_id="slack_agent",
        required=True,
        capability="message_history",
        visibility="catalog",
        configured=available,
        available=available,
        source="shared",
        missing_fields=(),
        fields=(),
        missing_capabilities=() if available else ("message_history",),
        reason_code=reason_code,
        reason=reason,
    )


@pytest.mark.asyncio
async def test_slack_status_explains_outdated_history_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_dependencies = []

    async def fake_resolve(_tenant_id, dependency):
        captured_dependencies.append(dependency)
        return _availability(available=False, reason_code="missing_scope")

    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: "bearer-token",
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.resolve_slack_dependency_availability",
        fake_resolve,
    )

    content = await render(PromptContext(agent_name="SlackAgent", tenant_id="tenant-a"))

    assert [dependency.capability for dependency in captured_dependencies] == ["message_history"]
    assert "Slack is still connected" in content
    assert "channel and thread history" in content
    assert "update Slack permissions" in content
    assert "Do not describe Slack as disconnected or the Slack tool as broken" in content


@pytest.mark.asyncio
async def test_slack_status_explains_when_slack_is_not_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(_tenant_id, _dependency):
        return _availability(available=False, reason_code="missing")

    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: "bearer-token",
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.resolve_slack_dependency_availability",
        fake_resolve,
    )

    content = await render(PromptContext(agent_name="MainAgent", tenant_id="tenant-a"))

    assert "Slack is not connected" in content
    assert "Ask the user to connect Slack" in content


@pytest.mark.asyncio
async def test_slack_status_is_omitted_when_availability_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_resolve(_tenant_id, _dependency):
        return _availability(
            available=False,
            reason_code=None,
            reason="Slack app credentials are not configured.",
        )

    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: "bearer-token",
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.resolve_slack_dependency_availability",
        fake_resolve,
    )

    with pytest.raises(PromptBlockEmpty):
        await render(PromptContext(agent_name="SlackAgent", tenant_id="tenant-a"))


@pytest.mark.asyncio
async def test_slack_status_is_omitted_before_prompt_builder_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_resolve(_tenant_id, _dependency):
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: "bearer-token",
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.resolve_slack_dependency_availability",
        slow_resolve,
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT._SLACK_STATUS_LOOKUP_TIMEOUT_SECONDS",
        0.01,
    )

    with pytest.raises(PromptBlockEmpty):
        await render(PromptContext(agent_name="SlackAgent", tenant_id="tenant-a"))


@pytest.mark.asyncio
async def test_slack_status_is_omitted_when_history_is_available(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(_tenant_id, _dependency):
        return _availability(available=True, reason_code=None)

    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: "bearer-token",
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.resolve_slack_dependency_availability",
        fake_resolve,
    )

    with pytest.raises(PromptBlockEmpty):
        await render(PromptContext(agent_name="SlackAgent", tenant_id="tenant-a"))


@pytest.mark.asyncio
async def test_slack_status_is_omitted_without_shared_auth_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: None,
    )

    with pytest.raises(PromptBlockEmpty):
        await render(PromptContext(agent_name="SlackAgent", tenant_id="tenant-a"))


@pytest.mark.asyncio
async def test_slack_status_is_omitted_when_integration_gating_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED",
        False,
    )
    monkeypatch.setattr(
        "content_packs.syncly.prompts.dynamic.slack_integration_status.PROMPT.get_bearer_token",
        lambda: "bearer-token",
    )

    with pytest.raises(PromptBlockEmpty):
        await render(PromptContext(agent_name="SlackAgent", tenant_id="tenant-a"))
