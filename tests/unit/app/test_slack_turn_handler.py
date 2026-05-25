from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.slack_turn_handler import UNMAPPED_SLACK_USER_MESSAGE, SlackAgentTurnHandler
from framework.slack.events import normalize_slack_event

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]


class FakeSlackClient:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def chat_postMessage(self, **kwargs):
        self.messages.append(kwargs)
        return {"ok": True}


class FakeIntegrationService:
    async def require_enabled_installation(self, tenant_id, slack_team_id):
        assert tenant_id == "tenant-a"
        assert slack_team_id == "T123"
        return SimpleNamespace(slack_team_id=slack_team_id, is_enabled=True)

    async def get_installation_tokens(self, tenant_id, slack_team_id):
        assert tenant_id == "tenant-a"
        assert slack_team_id == "T123"
        return SimpleNamespace(bot_token="xoxb-token")

    async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
        assert tenant_id == "tenant-a"
        assert slack_team_id == "T123"
        assert slack_user_id == "U123"
        return None


def _message_turn():
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    return turn


async def test_slack_turn_handler_posts_setup_message_for_unmapped_user() -> None:
    turn = _message_turn()
    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=FakeIntegrationService(),
    )

    await handler.handle_turn(turn)

    assert slack_client.messages == [
        {
            "channel": "D123",
            "thread_ts": "1737678000.123456",
            "text": UNMAPPED_SLACK_USER_MESSAGE,
        }
    ]


async def test_slack_turn_handler_reuses_thread_binding_and_grants_user_access(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            assert slack_user_id == "U123"
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            captured["binding_lookup"] = kwargs
            return SimpleNamespace(conversation_id="conv-slack-thread")

    class Runtime:
        def __init__(self, **kwargs) -> None:
            captured["runtime"] = kwargs
            self.last_conversation_id = None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            captured["bridge_init"] = kwargs

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["bridge_turn"] = turn
            captured["attachment_ids"] = attachment_ids
            captured["conversation_id"] = conversation_id

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr("app.slack_turn_handler.AgentFlowSlackRuntimeService", Runtime)
    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", upsert_grant)

    turn = _message_turn()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(turn)

    assert captured["binding_lookup"] == {
        "tenant_id": "tenant-a",
        "slack_team_id": "T123",
        "slack_channel_id": "D123",
        "slack_thread_ts": "1737678000.123456",
    }
    assert captured["grant"] == {
        "conversation_id": "conv-slack-thread",
        "grantee_type": "user",
        "grantee_id": "auth0|alice",
        "access_level": "editor",
        "grant_source": "slack_thread",
        "granted_by_user_id": "auth0|alice",
    }
    assert captured["conversation_id"] == "conv-slack-thread"


async def test_slack_turn_handler_creates_thread_binding_after_first_turn(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return None

        async def get_or_create_thread_binding(self, **kwargs):
            captured["created_binding"] = kwargs
            return SimpleNamespace(conversation_id=kwargs["conversation_id"]), True

    class Runtime:
        def __init__(self, **kwargs) -> None:
            self.last_conversation_id = "conv-new"

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["conversation_id"] = conversation_id

    monkeypatch.setattr("app.slack_turn_handler.AgentFlowSlackRuntimeService", Runtime)
    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)

    turn = _message_turn()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(turn)

    assert captured["conversation_id"] is None
    assert captured["created_binding"] == {
        "tenant_id": "tenant-a",
        "slack_team_id": "T123",
        "slack_channel_id": "D123",
        "slack_thread_ts": "1737678000.123456",
        "conversation_id": "conv-new",
        "created_by_slack_user_id": "U123",
        "created_by_user_id": "auth0|alice",
        "extra_metadata": {"origin_id": turn.origin_id, "route": "message.im"},
    }
