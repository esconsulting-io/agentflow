from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from app.slack_turn_handler import UNMAPPED_SLACK_USER_MESSAGE, SlackAgentTurnHandler, _binding_route
from framework.slack.events import normalize_slack_event
from framework.slack.interactive import (
    INTERRUPTED_NOTICE_TEXT,
    REGENERATE_ACTION_ID,
    REGENERATE_ALREADY_UPDATED_TEXT,
    REGENERATING_NOTICE_TEXT,
    SlackRegenerateAction,
    SlackRegenerateRequest,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]


class FakeSlackClient:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.updates: list[dict] = []

    async def chat_postMessage(self, **kwargs):
        self.messages.append(kwargs)
        return {"ok": True}

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ok": True}


def _regenerate_action() -> SlackRegenerateAction:
    return SlackRegenerateAction(
        target=SlackRegenerateRequest(
            team_id="T123",
            channel_id="D123",
            thread_ts="1737678000.123456",
            user_part_id="slack_msg_user",
        ),
        clicked_by_user_id="U123",
        notice_message_ts="1737690000.000100",
        notice_channel_id="D123",
    )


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


def _blank_assistant_turn():
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "assistant_thread_started",
                "assistant_thread": {
                    "channel_id": "D123",
                    "thread_ts": "1737678000.123456",
                },
                "user_id": "U123",
                "event_ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    return turn


async def _unexpected_conversation_create(**_kwargs):
    raise AssertionError("invalid Slack turn should be rejected before persistence")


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


async def test_slack_turn_handler_does_not_claim_blank_lifecycle_turn(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            captured["binding_lookup"] = kwargs
            return None

        async def get_or_create_thread_binding(self, **kwargs):
            captured["created_binding"] = kwargs
            return SimpleNamespace(conversation_id=kwargs["conversation_id"]), True

    class Bridge:
        def __init__(self, **kwargs) -> None:
            captured["bridge_init"] = kwargs

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["bridge_turn"] = turn

    async def get_or_create_conversation_by_origin(**kwargs):
        captured["conversation"] = kwargs
        return SimpleNamespace(id="conv-new"), True

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "app.slack_turn_handler.ConversationService.get_or_create_conversation_by_origin",
        get_or_create_conversation_by_origin,
    )
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", upsert_grant)

    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_blank_assistant_turn())

    assert captured == {}


async def test_slack_turn_handler_claims_thread_binding_before_first_turn(monkeypatch) -> None:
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
            self.last_conversation_id = None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["conversation_id"] = conversation_id

    async def resolve_agent(_agent_ref):
        return "agent-db"

    async def get_or_create_conversation_by_origin(**kwargs):
        captured["conversation"] = kwargs
        return SimpleNamespace(id="conv-new"), True

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr("app.slack_turn_handler.AgentFlowSlackRuntimeService", Runtime)
    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr(
        "app.slack_turn_handler.ConversationService.get_or_create_conversation_by_origin",
        get_or_create_conversation_by_origin,
    )
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", upsert_grant)

    normalized_turn = _message_turn()
    turn = replace(
        normalized_turn,
        origin_metadata={
            **normalized_turn.origin_metadata,
            "team_id": "forged-team",
            "route": "forged-route",
            "channel_type": "public_channel",
            "unexpected": "<script>",
        },
    )
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(turn)

    assert captured["conversation_id"] == "conv-new"
    assert captured["conversation"] == {
        "owner_user_id": "auth0|alice",
        "origin_type": "slack_thread",
        "origin_id": turn.origin_id,
        "title": "Slack D123",
        "agent_id": "agent-db",
        "origin_metadata": normalized_turn.origin_metadata,
        "context_refs": [dict(ref) for ref in turn.context_refs],
    }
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
    assert captured["grant"]["conversation_id"] == "conv-new"


async def test_slack_regenerate_redispatches_with_marker(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(conversation_id="conv-slack-thread")

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, **kwargs):
            captured["bridge_turn"] = turn
            captured["bridge_kwargs"] = kwargs

    async def get_conversation_part(part_id):
        captured["fetched_part_id"] = part_id
        return SimpleNamespace(
            id=part_id,
            conversation_id="conv-slack-thread",
            part_type="user",
            replaced_at=None,
            content="what is the revenue trend?",
        )

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.get_conversation_part", get_conversation_part)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", upsert_grant)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    # Notice button removed via chat.update before the re-run.
    assert len(slack_client.updates) == 1
    assert slack_client.updates[0]["ts"] == "1737690000.000100"
    assert slack_client.updates[0]["text"] == REGENERATING_NOTICE_TEXT

    assert captured["fetched_part_id"] == "slack_msg_user"
    bridge_turn = captured["bridge_turn"]
    assert bridge_turn.text == "what is the revenue trend?"
    bridge_kwargs = captured["bridge_kwargs"]
    assert bridge_kwargs["conversation_id"] == "conv-slack-thread"
    assert bridge_kwargs["regenerate_after_user_part_id"] == "slack_msg_user"
    # The cascade marker (regenerate_after_user_part_id) re-runs the existing turn, while a
    # fresh message_id in the Slack id space avoids colliding with the original user part on dedup.
    fresh_message_id = bridge_kwargs["message_id_override"]
    assert fresh_message_id != "slack_msg_user"
    assert fresh_message_id.startswith("slack_msg_")
    assert captured["grant"]["conversation_id"] == "conv-slack-thread"


async def test_slack_second_regenerate_off_override_part_succeeds(monkeypatch) -> None:
    """A retry-of-a-retry whose target is the live override part must dispatch a re-run.

    The first re-run failed mid-stream and its notice button targets the override
    (freshly-persisted) user part. Clicking it again with that override id as the target
    finds a non-replaced part and re-runs, so the user can keep retrying like on web.
    """
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(
                conversation_id="conv-slack-thread",
                extra_metadata={"route": "message.im"},
            )

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, **kwargs):
            captured["bridge_turn"] = turn
            captured["bridge_kwargs"] = kwargs

    async def get_conversation_part(part_id):
        # The override part from the prior failed re-run is live (not replaced).
        assert part_id == "slack_msg_override_first_rerun"
        return SimpleNamespace(
            id=part_id,
            conversation_id="conv-slack-thread",
            part_type="user",
            replaced_at=None,
            content="what is the revenue trend?",
        )

    async def upsert_grant(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.get_conversation_part", get_conversation_part)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", upsert_grant)

    action = SlackRegenerateAction(
        target=SlackRegenerateRequest(
            team_id="T123",
            channel_id="D123",
            thread_ts="1737678000.123456",
            user_part_id="slack_msg_override_first_rerun",
        ),
        clicked_by_user_id="U123",
        notice_message_ts="1737690000.000200",
        notice_channel_id="D123",
    )
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(action)

    bridge_kwargs = captured["bridge_kwargs"]
    assert bridge_kwargs["regenerate_after_user_part_id"] == "slack_msg_override_first_rerun"
    # A second fresh override id is minted (single source of truth on the turn + override).
    second_override = bridge_kwargs["message_id_override"]
    assert second_override != "slack_msg_override_first_rerun"
    assert captured["bridge_turn"].message_id == second_override
    # The original route is carried, not hardcoded to app_mention.
    assert captured["bridge_turn"].route == "message.im"


async def test_slack_regenerate_proceeds_when_notice_disable_fails(monkeypatch) -> None:
    """A failed notice-disable (chat.update raising) must not abort the re-run."""
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(conversation_id="conv-slack-thread", extra_metadata={"route": "message.im"})

    class FailingUpdateClient(FakeSlackClient):
        async def chat_update(self, **kwargs):
            raise RuntimeError("chat.update boom")

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, **kwargs):
            captured["ran"] = True

    async def get_conversation_part(part_id):
        return SimpleNamespace(
            id=part_id,
            conversation_id="conv-slack-thread",
            part_type="user",
            replaced_at=None,
            content="what is the revenue trend?",
        )

    async def upsert_grant(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.get_conversation_part", get_conversation_part)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", upsert_grant)

    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FailingUpdateClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    assert captured.get("ran") is True


async def test_slack_regenerate_restores_interrupted_notice_on_pre_stream_failure(monkeypatch) -> None:
    """A failure after the notice is disabled but before the bridge streams must not strand the user.

    The grant step raises here (standing in for any pre-stream throw: grant, runtime build, or
    turn build). The user would otherwise be left on a permanently-stuck "Regenerating…" notice
    with no terminal state, so the handler re-posts an actionable interrupted notice whose
    Regenerate button targets the still-live original part.
    """

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(conversation_id="conv-slack-thread", extra_metadata={"route": "message.im"})

    class Bridge:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("bridge must not run after a pre-stream grant failure")

    async def get_conversation_part(part_id):
        return SimpleNamespace(
            id=part_id,
            conversation_id="conv-slack-thread",
            part_type="user",
            replaced_at=None,
            content="what is the revenue trend?",
        )

    async def failing_grant(**kwargs):
        raise RuntimeError("grant boom")

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.get_conversation_part", get_conversation_part)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.upsert_grant", failing_grant)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    # The notice was first disabled to "Regenerating…" (chat.update).
    assert slack_client.updates[-1]["text"] == REGENERATING_NOTICE_TEXT
    # Then a fresh, actionable interrupted notice was posted with a Regenerate button.
    recovery = slack_client.messages[-1]
    assert recovery["text"] == INTERRUPTED_NOTICE_TEXT
    action_block = next(block for block in recovery["blocks"] if block["type"] == "actions")
    button = action_block["elements"][0]
    assert button["action_id"] == REGENERATE_ACTION_ID
    # The button targets the still-live original part so the user can retry.
    assert json.loads(button["value"])["u"] == "slack_msg_user"


async def test_slack_regenerate_no_ops_on_already_replaced_part(monkeypatch) -> None:
    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(conversation_id="conv-slack-thread")

    class Bridge:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("regenerate must not re-run an already-replaced part")

    async def get_conversation_part(part_id):
        return SimpleNamespace(
            id=part_id,
            conversation_id="conv-slack-thread",
            part_type="user",
            replaced_at="2026-06-16T00:00:00Z",
            content="stale",
        )

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.get_conversation_part", get_conversation_part)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    assert slack_client.updates[0]["text"] == REGENERATE_ALREADY_UPDATED_TEXT


async def test_slack_regenerate_handles_missing_thread_binding(monkeypatch) -> None:
    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(auth0_user_id="auth0|alice", email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("regenerate must not run without a thread binding")

    async def fail_fetch(_part_id):
        raise AssertionError("part fetch must not run without a thread binding")

    monkeypatch.setattr("app.slack_turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("app.slack_turn_handler.ConversationService.get_conversation_part", fail_fetch)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    assert slack_client.updates[0]["text"].startswith("I couldn't regenerate")


async def test_slack_turn_handler_rejects_mismatched_origin_id_before_claim(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.slack_turn_handler.ConversationService.get_or_create_conversation_by_origin",
        _unexpected_conversation_create,
    )

    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=FakeIntegrationService(),
    )
    turn = replace(_message_turn(), origin_id="slack:T123:D123:forged")

    with pytest.raises(ValueError, match="origin_id"):
        await handler._claim_thread_conversation(turn, auth0_user_id="auth0|alice", agent_id="agent-db")


async def test_slack_turn_handler_rejects_invalid_route_before_claim(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.slack_turn_handler.ConversationService.get_or_create_conversation_by_origin",
        _unexpected_conversation_create,
    )

    handler = SlackAgentTurnHandler(
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=FakeIntegrationService(),
    )
    turn = replace(_message_turn(), route="forged.route")

    with pytest.raises(ValueError, match="route"):
        await handler._claim_thread_conversation(turn, auth0_user_id="auth0|alice", agent_id="agent-db")


async def test_binding_route_carries_persisted_route() -> None:
    binding = SimpleNamespace(extra_metadata={"route": "message.im"})
    assert _binding_route(binding) == "message.im"


@pytest.mark.parametrize(
    "binding",
    [
        SimpleNamespace(extra_metadata=None),
        SimpleNamespace(extra_metadata="not-a-dict"),
        SimpleNamespace(extra_metadata={"origin_id": "slack:T123:D123:1.2"}),
        SimpleNamespace(extra_metadata={"route": "forged.route"}),
    ],
    ids=["none", "non_dict", "missing_key", "unrecognized_route"],
)
async def test_binding_route_falls_back_to_app_mention(binding) -> None:
    assert _binding_route(binding) == "app_mention"
