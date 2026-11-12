"""Direct coverage for ``_resolve_or_create_conversation``.

The chat / direct-tool / direct-sub-agent endpoints all funnel through this
helper. The continuation-vs-creation policy is load-bearing for the new
opaque-id contract, so it has dedicated unit coverage instead of relying on
integration tests that skip without DATABASE_URL.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
import pytest

from app.endpoints import chat_configuration_events, execution as execution_module
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.llm.model_registry import ReasoningConfig
from framework.services.agent_lab_conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_EXPERIMENT_ID_KEY,
    AGENT_LAB_METADATA_KEY,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|alice"),
        email="alice@example.com",
        tenant_name="syncly",
    )


def _conversation(**kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(**{"access_level": "owner", "origin_type": "user_chat", **kwargs})


def _agent_lab_session_metadata() -> dict[str, object]:
    return {
        AGENT_LAB_METADATA_KEY: {
            AGENT_LAB_CANDIDATES_KEY: [],
        }
    }


@pytest.mark.asyncio
async def test_continuation_returns_existing_conversation(monkeypatch):
    existing = _conversation(id="conv_abc12345", user_id=canonical_test_user_id("auth0|alice"), agent_id="MainAgent")
    get_conversation_mock = AsyncMock(return_value=existing)
    monkeypatch.setattr(execution_module.ConversationService, "get_conversation", get_conversation_mock)
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id="conv_abc12345",
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="user_chat",
    )

    assert was_created is False
    assert conversation is existing
    get_conversation_mock.assert_awaited_once_with("conv_abc12345", user_id=canonical_test_user_id("auth0|alice"))


@pytest.mark.asyncio
async def test_user_chat_continuation_allows_root_agent_switch(monkeypatch):
    existing = _conversation(id="conv_abc12345", user_id=canonical_test_user_id("auth0|alice"), agent_id="OtherAgent")
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    result = await execution_module._resolve_or_create_conversation(
        requested_conversation_id="conv_abc12345",
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="user_chat",
        allow_root_agent_switch=True,
    )

    assert result.was_created is False
    assert result.conversation is existing


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_origin", ["user_chat", "embedded_chat"])
async def test_stored_user_chat_origin_allows_switch_when_chat_surface_is_enabled(monkeypatch, stored_origin):
    existing = _conversation(
        id="conv_abc12345",
        agent_id="OtherAgent",
        origin_type=stored_origin,
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )

    result = await execution_module._resolve_or_create_conversation(
        requested_conversation_id="conv_abc12345",
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="workflow_chat",
        allow_root_agent_switch=True,
    )

    assert result.was_created is False
    assert result.conversation is existing


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_origin", ["user_chat", "embedded_chat"])
async def test_direct_execution_cannot_switch_stored_user_chat_origin(monkeypatch, stored_origin):
    existing = _conversation(
        id="conv_abc12345",
        agent_id="OtherAgent",
        origin_type=stored_origin,
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="user_chat",
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_origin", ["workflow_chat", "agent_lab", "direct_tool_chat", "direct_sub_agent_chat"])
async def test_user_chat_does_not_switch_workflow_conversation_agent(monkeypatch, stored_origin):
    existing = _conversation(
        id="conv_abc12345",
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="OtherAgent",
        origin_type=stored_origin,
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="user_chat",
            allow_root_agent_switch=True,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("experiment_id", [None, "different_eval"])
async def test_experiment_conversation_rejects_continuation_as_read_only(monkeypatch, experiment_id):
    existing = _conversation(
        id="conv_eval123",
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="EvaluationJudgeAgent",
        origin_type="experiment",
        origin_id="eval_current",
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_eval123",
            current_user=_user(),
            agent_id="EvaluationJudgeAgent",
            origin_type="experiment",
            experiment_id=experiment_id,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == {
        "error_code": "read_only_conversation",
        "message": "Conversation conv_eval123 is read-only.",
        "conversation_id": "conv_eval123",
    }
    assert exc.value.headers["X-AgentFlow-Error-Code"] == "read_only_conversation"


@pytest.mark.asyncio
async def test_switch_conversation_agent_for_turn_persists_selected_agent(monkeypatch):
    existing = _conversation(id="conv_abc12345", agent_id="OtherAgent")
    updated = _conversation(id="conv_abc12345", agent_id="MainAgent")
    update_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(execution_module.ConversationService, "update_conversation", update_mock)

    result = await execution_module._switch_conversation_agent_for_turn(
        existing,
        agent_id="MainAgent",
        agent_name="MainAgent",
    )

    assert result is updated
    update_mock.assert_awaited_once_with("conv_abc12345", agent_id="MainAgent")


@pytest.mark.asyncio
async def test_switch_conversation_agent_for_turn_rejects_sub_agent(monkeypatch):
    existing = _conversation(id="conv_abc12345", agent_id="MainAgent")
    update_mock = AsyncMock()
    monkeypatch.setattr(execution_module.ConversationService, "update_conversation", update_mock)
    monkeypatch.setattr(execution_module.AgentFactory, "inherits_parent_tools", lambda name: name == "DefaultSubAgent")

    with pytest.raises(HTTPException) as exc:
        await execution_module._switch_conversation_agent_for_turn(
            existing,
            agent_id="sub_agent_db_id",
            agent_name="DefaultSubAgent",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == {
        "error_code": "agent_not_chat_root",
        "message": "Agent DefaultSubAgent cannot be selected as a chat root.",
    }
    update_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_writes_timeline_only_agent_event(monkeypatch):
    previous_agent = SimpleNamespace(
        name="MainAgent",
        icon="agent",
        config=SimpleNamespace(label="Main", icon_color="blue"),
    )
    target_agent = SimpleNamespace(
        name="ResearchAgent",
        icon="magnifying_glass",
        config=SimpleNamespace(label="Research", icon_color="purple"),
    )
    write_event = AsyncMock()
    monkeypatch.setattr(chat_configuration_events, "get_agent_by_id", AsyncMock(return_value=previous_agent))
    monkeypatch.setattr(
        chat_configuration_events,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        chat_configuration_events,
        "write_root_agent_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Research this",
        message_id="msg-1",
        model="openai/gpt-5.5",
        chat_configuration_changes=[
            {
                "kind": "root_agent",
                "from_id": "agent-main",
                "to_id": "agent-research",
            }
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=target_agent,
        persist_root_agent=True,
        persist_model=False,
    )

    write_event.assert_awaited_once_with(
        conversation_id="conv-1",
        message_id="msg-1",
        from_agent_id="agent-main",
        to_agent_id="agent-research",
        from_agent_display="Main Agent",
        to_agent_display="Research Agent",
        icon="magnifying_glass",
        icon_color="purple",
    )


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_skips_already_applied_root_event(monkeypatch):
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Retry the turn",
        message_id="msg-1",
        model="openai/gpt-5.5",
        chat_configuration_changes=[
            {
                "kind": "root_agent",
                "from_id": "agent-main",
                "to_id": "agent-research",
            }
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    write_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_validates_model_target(monkeypatch):
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    target_agent = SimpleNamespace(
        name="MainAgent",
        icon="agent",
        config=SimpleNamespace(label="Main", icon_color="blue"),
    )
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="low",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.4",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "low",
            }
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=target_agent,
        persist_root_agent=False,
        persist_model=True,
    )

    write_event.assert_awaited_once_with(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.4",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.4",
        to_model_display="GPT-5.5 Thinking",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="low"),
    )


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_coalesces_model_and_reasoning_effort(monkeypatch):
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="high",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.4",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "high",
            },
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    write_event.assert_awaited_once_with(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.4",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.4",
        to_model_display="GPT-5.5 Thinking",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="high"),
    )


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_records_reasoning_effort_only(monkeypatch):
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="xhigh",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "xhigh",
            },
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    write_event.assert_awaited_once_with(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.5",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.5 Thinking",
        to_model_display="GPT-5.5 Thinking",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="xhigh"),
    )


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_records_requested_model(monkeypatch):
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Describe this image",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="low",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.4",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "low",
            }
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    write_event.assert_awaited_once_with(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.4",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.4",
        to_model_display="GPT-5.5 Thinking",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="low"),
    )


def test_validate_applied_chat_configuration_changes_rejects_mismatched_model_target():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.4",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.4",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "low",
            }
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "invalid_chat_configuration_change"


def test_validate_applied_chat_configuration_changes_rejects_mismatched_reasoning_effort_target():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="low",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "high",
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == {
        "error_code": "invalid_chat_configuration_change",
        "message": "The requested reasoning change does not match the reasoning applied by this turn.",
    }


@pytest.mark.parametrize(
    ("from_effort", "to_effort"),
    [
        ("none", "low"),
        ("low", "medium"),
        ("medium", "high"),
        ("high", "xhigh"),
    ],
)
def test_validate_applied_chat_configuration_changes_accepts_supported_reasoning_efforts(
    from_effort,
    to_effort,
):
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort=to_effort,
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": from_effort,
                "to_reasoning_effort": to_effort,
            },
        ],
    )

    chat_configuration_events.validate_applied_chat_configuration_changes(
        request=request,
        previous_agent_id="agent-main",
        target_agent_id="agent-main",
        root_agent_switch_requested=False,
    )


def test_validate_applied_chat_configuration_changes_rejects_effort_unsupported_by_model():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="max",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "max",
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert "is not supported by model" in exc.value.detail["message"]


def test_validate_applied_chat_configuration_changes_rejects_unsupported_effort_on_model_switch():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="xai/grok-3-mini",
        reasoning_effort="xhigh",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "xai/grok-3-mini",
                "from_reasoning_effort": "xhigh",
                "to_reasoning_effort": "xhigh",
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert "is not supported by model" in exc.value.detail["message"]


def test_validate_applied_chat_configuration_changes_rejects_carried_effort_on_a_non_reasoning_model():
    """Switching to a model with no reasoning controls must not carry an effort target."""
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="xai/grok-3",
        reasoning_effort="high",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "xai/grok-3",
                "from_reasoning_effort": "high",
                "to_reasoning_effort": "high",
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert "is not supported by model 'xai/grok-3'" in exc.value.detail["message"]


def test_validate_applied_chat_configuration_changes_rejects_effort_change_for_non_reasoning_model():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="xai/grok-3",
        reasoning_effort="high",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.5",
                "to_id": "xai/grok-3",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "high",
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert "is not supported by model 'xai/grok-3'" in exc.value.detail["message"]


def test_validate_applied_chat_configuration_changes_rejects_invalid_source_effort():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        reasoning_effort="low",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "xai/grok-3-mini",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "medium",
                "to_reasoning_effort": "low",
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["message"] == ("The source reasoning configuration is not supported by the source model.")


def test_validate_applied_chat_configuration_changes_accepts_a_canonical_reasoning_change():
    """A new-contract client sends ``reasoning``; the runtime rejects sending
    ``reasoning_effort`` alongside it, so requiring the legacy field here made
    this surface unreachable by construction."""
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openrouter/qwen/qwen3.7-max",
        reasoning={"mode": "enabled"},
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openrouter/qwen/qwen3.7-max",
                "to_id": "openrouter/qwen/qwen3.7-max",
                "from_reasoning": {"mode": "disabled"},
                "to_reasoning": {"mode": "enabled"},
            },
        ],
    )

    chat_configuration_events.validate_applied_chat_configuration_changes(
        request=request,
        previous_agent_id="agent-main",
        target_agent_id="agent-main",
        root_agent_switch_requested=False,
    )


def test_validate_applied_chat_configuration_changes_accepts_a_budget_mode_change():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="anthropic/claude-sonnet-4-5-20250929",
        reasoning={"mode": "budget", "reasoning_budget_tokens": 3000},
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "anthropic/claude-sonnet-4-5-20250929",
                "to_id": "anthropic/claude-sonnet-4-5-20250929",
                "from_reasoning": {"mode": "effort", "effort": "low"},
                "to_reasoning": {"mode": "budget", "reasoning_budget_tokens": 3000},
            },
        ],
    )

    chat_configuration_events.validate_applied_chat_configuration_changes(
        request=request,
        previous_agent_id="agent-main",
        target_agent_id="agent-main",
        root_agent_switch_requested=False,
    )


def test_validate_applied_chat_configuration_changes_rejects_a_canonical_target_the_turn_did_not_apply():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="anthropic/claude-sonnet-4-5-20250929",
        reasoning={"mode": "effort", "effort": "high"},
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "anthropic/claude-sonnet-4-5-20250929",
                "to_id": "anthropic/claude-sonnet-4-5-20250929",
                "from_reasoning": {"mode": "effort", "effort": "low"},
                "to_reasoning": {"mode": "budget", "reasoning_budget_tokens": 3000},
            },
        ],
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id="agent-main",
            target_agent_id="agent-main",
            root_agent_switch_requested=False,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["message"] == (
        "The requested reasoning change does not match the reasoning applied by this turn."
    )


@pytest.mark.asyncio
async def test_persist_records_a_budget_mode_change_with_structured_intent(monkeypatch):
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="anthropic/claude-sonnet-4-5-20250929",
        reasoning={"mode": "budget", "reasoning_budget_tokens": 3000},
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "anthropic/claude-sonnet-4-5-20250929",
                "to_id": "anthropic/claude-sonnet-4-5-20250929",
                "from_reasoning": {"mode": "effort", "effort": "low"},
                "to_reasoning": {"mode": "budget", "reasoning_budget_tokens": 3000},
            },
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    write_event.assert_awaited_once()
    recorded = write_event.await_args.kwargs
    assert recorded["from_reasoning"] == ReasoningConfig(mode="effort", effort="low")
    assert recorded["to_reasoning"] == ReasoningConfig(mode="budget", reasoning_budget_tokens=3000)


def test_validate_applied_chat_configuration_changes_rejects_missing_previous_root_agent():
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
    )

    with pytest.raises(HTTPException) as exc:
        chat_configuration_events.validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id=None,
            target_agent_id="agent-research",
            root_agent_switch_requested=True,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == {
        "error_code": "conversation_agent_missing",
        "message": "The existing conversation has no root agent to transition from.",
    }


@pytest.mark.asyncio
async def test_persist_applied_chat_configuration_changes_is_best_effort(monkeypatch):
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )
    warning = Mock()
    monkeypatch.setattr(chat_configuration_events.logger, "warning", warning)
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model="openai/gpt-5.5",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": "openai/gpt-5.4",
                "to_id": "openai/gpt-5.5",
                "from_reasoning_effort": "low",
                "to_reasoning_effort": "low",
            }
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    warning.assert_called_once()


@pytest.mark.asyncio
async def test_continuation_rejects_wrong_agent_scope(monkeypatch):
    existing = _conversation(id="conv_abc12345", user_id=canonical_test_user_id("auth0|alice"), agent_id="OtherAgent")
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="workflow_chat",
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"
    assert "belongs to agent OtherAgent" in exc.value.detail["message"]
    assert exc.value.detail["actual_agent_id"] == "OtherAgent"
    assert exc.value.detail["expected_agent_id"] == "MainAgent"
    assert exc.value.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
async def test_continuation_rejects_agent_scope_requiring_whitespace_repair(monkeypatch):
    existing = _conversation(id="conv_abc12345", user_id=canonical_test_user_id("auth0|alice"), agent_id=" MainAgent ")
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="workflow_chat",
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"
    assert "belongs to agent  MainAgent " in exc.value.detail["message"]
    assert exc.value.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
async def test_continuation_rejects_unscoped_conversation(monkeypatch):
    existing = _conversation(id="conv_abc12345", user_id=canonical_test_user_id("auth0|alice"), agent_id=None)
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="workflow_chat",
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"
    assert "is not associated with an agent" in exc.value.detail["message"]
    assert exc.value.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
async def test_continuation_rejects_conversation_missing_agent_scope(monkeypatch):
    existing = _conversation(id="conv_abc12345", user_id=canonical_test_user_id("auth0|alice"))
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="workflow_chat",
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"
    assert "is not associated with an agent" in exc.value.detail["message"]
    assert exc.value.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
async def test_continuation_with_unknown_id_raises_404(monkeypatch):
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=None),
    )

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_unknown123",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="user_chat",
        )

    assert exc.value.status_code == 404
    assert "conv_unknown123" in exc.value.detail


@pytest.mark.asyncio
async def test_agent_lab_continuation_rejects_non_lane_conversation_with_400(monkeypatch):
    existing = _conversation(
        id="conv_abc12345",
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="MainAgent",
        origin_type="agent_lab",
        metadata=_agent_lab_session_metadata(),
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="agent_lab",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Conversation conv_abc12345 is not an Agent Lab candidate conversation."


@pytest.mark.asyncio
async def test_existing_agent_lab_session_rejects_non_agent_lab_continuation_with_400(monkeypatch):
    existing = _conversation(
        id="conv_abc12345",
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="MainAgent",
        origin_type="agent_lab",
        metadata=_agent_lab_session_metadata(),
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_abc12345",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="user_chat",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Conversation conv_abc12345 is not an Agent Lab candidate conversation."


@pytest.mark.asyncio
async def test_existing_historical_agent_lab_lane_cannot_be_reused_for_execution(monkeypatch):
    lane = _conversation(
        id="conv_lane123",
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="MainAgent",
        origin_type="agent_lab",
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_EXPERIMENT_ID_KEY: "lab_parent",
                AGENT_LAB_CANDIDATE_ID_KEY: "candidate-main",
            }
        },
    )
    guard = AsyncMock(
        side_effect=HTTPException(
            status_code=409,
            detail="Agent Lab session is read-only because these targets are no longer available: Removed target",
        )
    )
    monkeypatch.setattr(execution_module.ConversationService, "get_conversation", AsyncMock(return_value=lane))
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))
    monkeypatch.setattr("app.endpoints.agent_lab._require_writable_agent_lab_conversation", guard)

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_lane123",
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="user_chat",
        )

    assert exc.value.status_code == 409
    guard.assert_awaited_once_with(lane)


@pytest.mark.asyncio
async def test_creation_with_origin_id_dedups_via_origin_lookup(monkeypatch):
    dedup_result = SimpleNamespace(
        id="conv_dedup123456", user_id=canonical_test_user_id("auth0|alice"), agent_id="MainAgent"
    )
    dedup_mock = AsyncMock(return_value=(dedup_result, False))
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_or_create_conversation_by_origin",
        dedup_mock,
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id=None,
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="system_chat",
        origin_id="2026-05-12",
        origin_metadata={"surface": "day_at_a_glance"},
    )

    assert was_created is False
    assert conversation is dedup_result
    dedup_mock.assert_awaited_once()
    kwargs: dict[str, Any] = dedup_mock.await_args.kwargs
    assert kwargs["owner_user_id"] == canonical_test_user_id("auth0|alice")
    assert kwargs["origin_type"] == "system_chat"
    assert kwargs["origin_id"] == "2026-05-12"
    assert kwargs["origin_metadata"] == {"surface": "day_at_a_glance"}


@pytest.mark.asyncio
async def test_origin_dedup_rejects_wrong_agent_scope(monkeypatch):
    dedup_result = SimpleNamespace(
        id="conv_dedup123456", user_id=canonical_test_user_id("auth0|alice"), agent_id="OtherAgent"
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_or_create_conversation_by_origin",
        AsyncMock(return_value=(dedup_result, False)),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id=None,
            current_user=_user(),
            agent_id="MainAgent",
            origin_type="system_chat",
            origin_id="2026-05-12",
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "conversation_agent_mismatch"
    assert "belongs to agent OtherAgent" in exc.value.detail["message"]
    assert exc.value.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


@pytest.mark.asyncio
async def test_origin_dedup_syncs_managed_access_grants_after_editor_check(monkeypatch):
    dedup_result = SimpleNamespace(
        id="conv_dedup123456", user_id=canonical_test_user_id("auth0|alice"), agent_id="MainAgent"
    )
    access_mock = AsyncMock(return_value=None)
    sync_mock = AsyncMock(return_value=None)
    sync_refs_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_or_create_conversation_by_origin",
        AsyncMock(return_value=(dedup_result, False)),
    )
    monkeypatch.setattr(execution_module.ConversationService, "sync_managed_access_grants", sync_mock)
    monkeypatch.setattr(execution_module.ConversationService, "sync_context_refs", sync_refs_mock)
    monkeypatch.setattr(execution_module, "require_conversation_access", access_mock)

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id=None,
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="workflow_chat",
        origin_id="journey:node:record",
        access_grants=[
            {
                "grantee_type": "tenant",
                "grantee_id": "*",
                "access_level": "viewer",
                "grant_source": "conversation_access_visibility",
            }
        ],
        context_refs=[
            {
                "ref_system": "syncly",
                "ref_type": "account",
                "ref_id": "acc_1",
                "relationship": "account",
            }
        ],
        managed_access_grant_sources=frozenset({"conversation_access_visibility", "conversation_access_share"}),
    )

    assert was_created is False
    assert conversation is dedup_result
    access_mock.assert_awaited_once_with(
        "conv_dedup123456", canonical_test_user_id("auth0|alice"), required_access_level="editor"
    )
    sync_mock.assert_awaited_once()
    assert sync_mock.await_args.kwargs["conversation_id"] == "conv_dedup123456"
    assert sync_mock.await_args.kwargs["managed_sources"] == frozenset(
        {"conversation_access_visibility", "conversation_access_share"}
    )
    sync_refs_mock.assert_awaited_once_with(
        conversation_id="conv_dedup123456",
        context_refs=[
            {
                "ref_system": "syncly",
                "ref_type": "account",
                "ref_id": "acc_1",
                "relationship": "account",
            }
        ],
    )


@pytest.mark.asyncio
async def test_origin_dedup_syncs_empty_context_refs_when_explicit(monkeypatch):
    dedup_result = SimpleNamespace(
        id="conv_dedup123456", user_id=canonical_test_user_id("auth0|alice"), agent_id="MainAgent"
    )
    sync_refs_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_or_create_conversation_by_origin",
        AsyncMock(return_value=(dedup_result, False)),
    )
    monkeypatch.setattr(execution_module.ConversationService, "sync_context_refs", sync_refs_mock)
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id=None,
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="workflow_chat",
        origin_id="journey:node:record",
        context_refs=[],
    )

    assert was_created is False
    assert conversation is dedup_result
    sync_refs_mock.assert_awaited_once_with(
        conversation_id="conv_dedup123456",
        context_refs=[],
    )


@pytest.mark.asyncio
async def test_creation_without_origin_id_calls_plain_create(monkeypatch):
    fresh = SimpleNamespace(id="conv_fresh123456", user_id=canonical_test_user_id("auth0|alice"), agent_id="MainAgent")
    create_mock = AsyncMock(return_value=fresh)
    monkeypatch.setattr(execution_module.ConversationService, "create_conversation", create_mock)

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id=None,
        current_user=_user(),
        agent_id="MainAgent",
        origin_type="user_chat",
    )

    assert was_created is True
    assert conversation is fresh
    create_mock.assert_awaited_once()
    kwargs: dict[str, Any] = create_mock.await_args.kwargs
    assert kwargs["owner_user_id"] == canonical_test_user_id("auth0|alice")
    assert kwargs["origin_type"] == "user_chat"
    assert kwargs.get("origin_id") is None
