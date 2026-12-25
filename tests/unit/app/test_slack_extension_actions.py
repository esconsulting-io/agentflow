"""Registered message buttons must use the existing tenant and account boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.database.connection import tenant_context
from agentflow_core.slack import actions, http_dispatcher, turn_job
from agentflow_core.slack.actions import normalize_registered_action, register_slack_action
from agentflow_core.slack.http_dispatcher import SlackHttpDispatcher
from agentflow_core.slack.turn_handler import SlackAgentTurnHandler


@pytest.fixture(autouse=True)
def isolated_handlers():
    with actions.isolated_slack_actions_for_testing():
        yield


def payload():
    return {
        "type": "block_actions",
        "team": {"id": "T123"},
        "api_app_id": "A123",
        "user": {"id": "U123"},
        "channel": {"id": "C123"},
        "container": {"channel_id": "C123", "message_ts": "1737678001.123456"},
        "message": {"ts": "1737678001.123456", "thread_ts": "1737678000.123456", "user": "UBOT"},
        "actions": [
            {"type": "button", "action_id": "example.choose", "value": "saved-item", "action_ts": "1737678002.123456"}
        ],
    }


async def choose(_context):
    return None


def test_registered_button_identity_preserves_original_click_and_rejects_conflicting_routes():
    register_slack_action("example.choose", choose)
    body = payload()
    action = normalize_registered_action(body)
    assert action is not None
    assert action.thread_ts == "1737678000.123456"
    assert action.action_ts == "1737678002.123456"
    assert normalize_registered_action(body).delivery_id == action.delivery_id
    body["actions"][0]["action_ts"] = "1737678003.123456"
    assert normalize_registered_action(body).delivery_id != action.delivery_id
    body["channel"]["id"] = "C999"
    assert normalize_registered_action(body) is None


@pytest.mark.parametrize("change", ["unknown", "multiple", "timestamp", "user", "message"])
def test_unsupported_or_malformed_buttons_do_not_enter_registered_handlers(change):
    register_slack_action("example.choose", choose)
    body = payload()
    if change == "unknown":
        body["actions"][0]["action_id"] = "unregistered"
    elif change == "multiple":
        body["actions"].append(dict(body["actions"][0]))
    elif change == "timestamp":
        body["actions"][0]["action_ts"] = "not-a-timestamp"
    elif change == "user":
        body["user"]["id"] = 123
    else:
        body["message"]["ts"] = "1737678999.123456"
    assert normalize_registered_action(body) is None


@pytest.mark.asyncio
async def test_dispatcher_routes_registered_button_only_through_installed_app(monkeypatch):
    register_slack_action("example.choose", choose)
    service = SimpleNamespace(
        get_installation=AsyncMock(return_value=SimpleNamespace(is_enabled=True, app_id="A123")),
    )
    handler = SimpleNamespace(handle_action=AsyncMock())
    dispatcher = SlackHttpDispatcher(integration_service=service)
    with http_dispatcher.slack_turn_handler_factory_for_testing(lambda **_kwargs: handler):
        await dispatcher.dispatch_interactivity(payload(), "tenant_a")
        assert handler.handle_action.await_args.args[0].value == "saved-item"
        service.get_installation.return_value.app_id = "A999"
        handler.handle_action.reset_mock()
        await dispatcher.dispatch_interactivity(payload(), "tenant_a")
    handler.handle_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_action_handler_requires_bot_owned_thread_and_original_bot_message(monkeypatch):
    received = []

    async def record(context):
        received.append((context.principal_id, context.conversation_id, context.action.value))
        return "Continue the saved item"

    register_slack_action("example.choose", record)
    service = SimpleNamespace(
        bot_id="bot-binding",
        get_thread_binding=AsyncMock(return_value=SimpleNamespace(conversation_id="saved-conversation")),
        get_installation=AsyncMock(return_value=SimpleNamespace(bot_user_id="UBOT")),
    )
    context = SimpleNamespace(
        is_mapped=True,
        principal_user_id="mapped-user",
        slack_client=SimpleNamespace(chat_postEphemeral=AsyncMock()),
        access_error="Link your account first.",
    )
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant_a",
        slack_client=context.slack_client,
        integration_service=service,
    )
    monkeypatch.setattr(handler, "_resolve_turn_context", AsyncMock(return_value=context))
    monkeypatch.setattr(handler, "_grant_thread_editor", AsyncMock())
    continued = AsyncMock()
    monkeypatch.setattr(handler, "_handle_thread_turn", continued)
    action = normalize_registered_action(payload())
    await handler.handle_action(action)
    assert received == [("mapped-user", "saved-conversation", "saved-item")]
    turn = continued.await_args.args[0]
    assert (turn.route, turn.user_id, turn.channel_id, turn.thread_ts) == (
        "block_action",
        "U123",
        "C123",
        "1737678000.123456",
    )
    assert turn.text == "Continue the saved item"
    assert turn.message_id == action.to_turn(turn.text).message_id
    context.is_mapped = False
    await handler.handle_action(action)
    context.slack_client.chat_postEphemeral.assert_awaited_once()
    assert len(received) == 1
    context.is_mapped = True
    service.get_thread_binding.return_value = None
    with pytest.raises(ValueError, match="bot-owned thread"):
        await handler.handle_action(action)
    service.get_thread_binding.return_value = SimpleNamespace(conversation_id="saved-conversation")
    service.get_installation.return_value.bot_user_id = "UOTHERBOT"
    with pytest.raises(ValueError, match="posted by this bot"):
        await handler.handle_action(action)
    assert len(received) == 1


@pytest.mark.asyncio
async def test_registered_callback_reaches_durable_job_with_stable_identity_and_no_response_credentials(monkeypatch):
    register_slack_action("example.choose", choose)
    service = SimpleNamespace(
        bot_id=uuid4(),
        get_installation=AsyncMock(return_value=SimpleNamespace(is_enabled=True, app_id="A123")),
        find_user_link_by_slack_user=AsyncMock(return_value=SimpleNamespace(principal_id="mapped-user")),
    )
    monkeypatch.setattr(turn_job, "get_slack_integration_service", lambda _bot_id: service)
    persisted_callbacks, persisted_jobs = [], []

    async def save_callback(name, body):
        persisted_callbacks.append((name, body))

    async def save_job(**values):
        persisted_jobs.append(values)

    monkeypatch.setattr(http_dispatcher, "enqueue_outbox", save_callback)
    monkeypatch.setattr(turn_job, "create_job", save_job)
    body = {**payload(), "token": "legacy-test-token", "response_url": "https://hooks.slack.test/fixture"}
    await SlackHttpDispatcher(integration_service=service).enqueue_interactivity(body, "tenant_a")
    name, saved = persisted_callbacks[0]
    assert name == "slack_interactivity"
    assert "token" not in saved["payload"] and "response_url" not in saved["payload"]
    session = object()
    async with tenant_context("tenant_a"):
        await http_dispatcher._handle_slack_interactivity_outbox(saved, session=session)
        await http_dispatcher._handle_slack_interactivity_outbox(saved, session=session)
    assert persisted_jobs[0]["session"] is persisted_jobs[1]["session"] is session
    assert persisted_jobs[0]["job_id"] == persisted_jobs[1]["job_id"]
    metadata = persisted_jobs[0]["metadata"]
    assert metadata.operation == "slack_turn"
    assert metadata.config["linked_principal_id"] == "mapped-user"
    assert metadata.config["payload"]["actions"][0]["action_ts"] == "1737678002.123456"
