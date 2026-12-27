from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.attachment_policy import MAX_ATTACHMENT_FILE_COUNT
from agentflow_core.slack.events import SlackAssistantContext, normalize_slack_event
from agentflow_core.slack.file_ingest import SlackFileIngestError
from agentflow_core.slack.identity import slack_bot_identity
from agentflow_core.slack.interactive import (
    INTERRUPTED_NOTICE_TEXT,
    REGENERATE_ACTION_ID,
    REGENERATE_ALREADY_UPDATED_TEXT,
    REGENERATING_NOTICE_TEXT,
    SlackRegenerateAction,
    SlackRegenerateRequest,
)
from agentflow_core.slack.stream_sink import SlackStreamError
from agentflow_core.slack.turn_handler import (
    UNMAPPED_SLACK_USER_MESSAGE,
    SlackAgentTurnHandler,
    _assistant_context_ref,
    _binding_route,
    _replace_assistant_context_refs,
)
from agentflow_core.utils.principal_ref import PrincipalRef

pytestmark = [pytest.mark.asyncio]

_CANONICAL_ALICE_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.auth0.test",
    subject="auth0|alice",
    kind="human",
).user_id


@pytest.fixture(autouse=True)
def _default_agent_resolver(monkeypatch) -> None:
    async def resolve_agent(agent_ref: str) -> str | None:
        assert agent_ref == "agent-db-main"
        return "agent-db-main"

    monkeypatch.setattr("agentflow_core.slack.turn_handler.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.get_slack_integration_service", lambda: FakeIntegrationService()
    )
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.SlackWorkspaceAccessService.enabled", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent-db-main")),
    )


class FakeSlackClient:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.updates: list[dict] = []
        self.conversations_info_calls: list[dict] = []
        self.conversations: dict[str, dict] = {
            "C999": {"id": "C999", "name": "sales", "is_channel": True, "is_private": False}
        }

    async def chat_postMessage(self, **kwargs):
        self.messages.append(kwargs)
        return {"ok": True}

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ok": True}

    async def conversations_info(self, **kwargs):
        self.conversations_info_calls.append(kwargs)
        channel_id = kwargs["channel"]
        channel = self.conversations.get(channel_id)
        if channel is None:
            return {"ok": False, "error": "channel_not_found"}
        return {"ok": True, "channel": channel}


@pytest.mark.parametrize("inherited", [False, True])
async def test_slack_turn_rejects_too_many_files_before_download(inherited):
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService, tenant_id="tenant-a", slack_client=FakeSlackClient()
    )
    client = SimpleNamespace(
        conversations_history=AsyncMock(
            return_value={
                "ok": True,
                "messages": [{"ts": "10.000001", "files": [{"id": "FPARENT"}]}],
            }
        )
    )
    count = MAX_ATTACHMENT_FILE_COUNT if inherited else MAX_ATTACHMENT_FILE_COUNT + 1
    turn = replace(_message_turn(), file_ids=tuple(f"F{index}" for index in range(count)))
    if inherited:
        turn = replace(turn, thread_ts="10.000001")

    with pytest.raises(SlackFileIngestError, match=f"at most {MAX_ATTACHMENT_FILE_COUNT} attachments"):
        await handler._ingest_files(
            turn,
            principal_id="auth0|alice",
            bot_token="xoxb-token",
            slack_client=client,
            conversation_id="conv-1",
        )


@pytest.mark.parametrize(
    "direct, history, expected",
    [
        ([], {"ok": True, "messages": [{"ts": "10.000001", "files": [{"id": "FROOT"}]}]}, ["FROOT"]),
        (
            [{"id": "FBOTH"}],
            {"ok": True, "messages": [{"ts": "10.000001", "files": [{"id": "FROOT"}, {"id": "FBOTH"}]}]},
            ["FBOTH", "FROOT"],
        ),
        ([{"id": "FBOTH"}], {"ok": True, "messages": [{"ts": "9.000001", "files": [{"id": "FUNRELATED"}]}]}, ["FBOTH"]),
        ([{"id": "FBOTH"}], {"ok": False, "error": "missing_scope"}, ["FBOTH"]),
    ],
)
async def test_mention_imports_only_exact_parent_and_keeps_direct_files(monkeypatch, direct, history, expected):
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U123",
                "ts": "11.000001",
                "thread_ts": "10.000001",
                "text": "<@UPIC> edit this",
                "files": direct,
            },
        }
    )
    assert turn is not None
    client = SimpleNamespace(conversations_history=AsyncMock(return_value=history))
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService, tenant_id="tenant-a", slack_client=client
    )
    ids = {key: str(uuid4()) for key in expected}
    downloaded = []

    async def ingest(file_id, **kwargs):
        downloaded.append(file_id)
        assert kwargs["conversation_id"] == "conv-1"
        return {"file_id": ids[file_id]}

    monkeypatch.setattr("agentflow_core.slack.turn_handler.ingest_slack_file", ingest)
    result = await handler._ingest_files(
        turn,
        principal_id="auth0|alice",
        bot_token="xoxb-token",
        slack_client=client,
        conversation_id="conv-1",
    )
    client.conversations_history.assert_awaited_once_with(channel="C123", latest="10.000001", inclusive=True, limit=1)
    assert downloaded == expected
    assert result == list(ids.values())


async def test_slack_turn_ingestion_rejects_noncanonical_ingestion_result(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ingest_slack_file(*_args, **_kwargs):
        return {"attachment_id": "legacy-id"}

    monkeypatch.setattr("agentflow_core.slack.turn_handler.ingest_slack_file", _ingest_slack_file)

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService, tenant_id="tenant-a", slack_client=FakeSlackClient()
    )

    with pytest.raises(SlackFileIngestError, match="returned no file_id"):
        await handler._ingest_files(
            replace(_message_turn(), file_ids=("F123",)),
            principal_id="auth0|alice",
            bot_token="xoxb-token",
            slack_client=FakeSlackClient(),
            conversation_id="conv-1",
        )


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
    start_human_turn = AsyncMock()
    from agentflow_core.slack.slack_integration_service import DEFAULT_SLACK_BOT_ID as bot_id

    async def get_thread_binding(self, **kwargs):
        return None

    async def require_bot(self, *, tenant_id):
        assert tenant_id == "tenant-a"
        return SimpleNamespace(
            agent_id="agent-db-main", is_active=True, bot_scopes=["channels:history", "groups:history", "mpim:history"]
        )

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


async def test_replace_assistant_context_refs_accepts_tuple_input() -> None:
    existing = (
        {
            "ref_system": "slack",
            "relationship": "active_context",
            "ref_id": "COLD",
            "metadata": {"source": "assistant_context"},
        },
        {
            "ref_system": "slack",
            "relationship": "origin",
            "ref_id": "D123",
            "metadata": {"source": "slack_thread"},
        },
    )
    replacement = {
        "ref_system": "slack",
        "relationship": "active_context",
        "ref_id": "C999",
        "metadata": {"source": "assistant_context"},
    }

    refs = _replace_assistant_context_refs(existing, replacement)

    assert refs == [dict(existing[1]), replacement]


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


def _assistant_context_turn(event_type: str = "assistant_thread_context_changed"):
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": event_type,
                "assistant_thread": {
                    "channel_id": "D123",
                    "thread_ts": "1737678000.123456",
                    "context": {"channel_id": "C999", "team_id": "T123"},
                },
                "user_id": "U123",
                "event_ts": "1737678001.000000",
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
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=FakeIntegrationService(),
    )

    await handler.handle_turn(turn)

    assert slack_client.messages == [
        {
            "channel": "D123",
            "thread_ts": "1737678000.123456",
            "markdown_text": UNMAPPED_SLACK_USER_MESSAGE,
        }
    ]


async def test_slack_thread_editor_grant_skips_existing_owner_grant(monkeypatch) -> None:
    async def upsert_grant(**_kwargs):
        raise ValueError("Owner grants cannot be changed through conversation grant upserts")

    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=FakeIntegrationService(),
    )

    await handler._grant_thread_editor(conversation_id="conv-owner", principal_id=_CANONICAL_ALICE_ID)


@pytest.mark.parametrize("channel_type", ["im", "channel", "group", "mpim"])
async def test_slack_turn_handler_reuses_thread_binding_and_grants_user_access(monkeypatch, channel_type) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        notify_thread_peers = AsyncMock()

        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            assert slack_user_id == "U123"
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            captured["binding_lookup"] = kwargs
            return SimpleNamespace(conversation_id="conv-slack-thread")

    class Runtime:
        def __init__(self, **kwargs) -> None:
            captured["runtime"] = kwargs
            self.last_conversation_id = None

    class Bridge:
        delivered_ts = "1737678002.123456"

        def __init__(self, **kwargs) -> None:
            captured["bridge_init"] = kwargs

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["bridge_turn"] = turn
            captured["attachment_ids"] = attachment_ids
            captured["conversation_id"] = conversation_id
            return "done" if channel_type != "im" else None

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.build_slack_follow_up_messages",
        AsyncMock(side_effect=AssertionError("Unsupported Slack surfaces must not generate invisible follow-ups")),
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "E-thread-reply",
            "event": {
                "type": "message",
                "channel_type": channel_type,
                "channel": "D123" if channel_type == "im" else "C123",
                "thread_ts": "1737678000.123456",
                "ts": "1737678001.123456",
                "user": "U123",
                "text": "Try again pic",
            },
        }
    )
    client = FakeSlackClient()
    client.conversations_history = AsyncMock(
        return_value={"ok": True, "messages": [{"ts": "1737678000.123456", "files": [{"id": "FPARENT"}]}]}
    )
    parent_id = str(uuid4())
    ingest = AsyncMock(return_value={"file_id": parent_id})
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ingest_slack_file", ingest)
    handler = SlackAgentTurnHandler(
        runtime_factory=Runtime,
        tenant_id="tenant-a",
        slack_client=client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(turn)

    if channel_type in ("group", "channel"):
        LinkedIntegrationService.notify_thread_peers.assert_awaited_once_with(
            "tenant-a", "T123", "C123", turn.thread_ts, Bridge.delivered_ts, channel_type
        )
    assert ingest.await_args.args == ("FPARENT",)
    assert captured["attachment_ids"] == [parent_id]
    assert captured["binding_lookup"] == {
        "tenant_id": "tenant-a",
        "slack_team_id": "T123",
        "slack_channel_id": "D123" if channel_type == "im" else "C123",
        "slack_thread_ts": "1737678000.123456",
    }
    assert captured["grant"] == {
        "conversation_id": "conv-slack-thread",
        "grantee_type": "user",
        "grantee_id": _CANONICAL_ALICE_ID,
        "access_level": "editor",
        "grant_source": "slack_thread",
        "granted_by_user_id": _CANONICAL_ALICE_ID,
    }
    assert captured["bridge_init"]["agent_ref"] == "agent-db-main"
    assert captured["conversation_id"] == "conv-slack-thread"


async def test_slack_turn_handler_sets_follow_up_prompts_after_response(monkeypatch) -> None:
    sequence: list[tuple[str, object]] = []

    class AssistantSlackClient(FakeSlackClient):
        async def assistant_threads_setSuggestedPrompts(self, **kwargs):
            sequence.append(("prompts", kwargs))
            return {"ok": True}

        async def assistant_threads_setStatus(self, **kwargs):
            sequence.append(("status", kwargs))
            return {"ok": True}

        async def assistant_threads_setTitle(self, **kwargs):
            sequence.append(("title", kwargs))
            return {"ok": True}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(conversation_id="conv-slack-thread")

    class Runtime:
        def __init__(self, **kwargs) -> None:
            self.last_conversation_id = None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            self.status_callback = kwargs["status_callback"]

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> str:
            sequence.append(("bridge", conversation_id))
            await self.status_callback("Checking tenant tools...")
            return "Generated answer"

    async def upsert_grant(**kwargs):
        return SimpleNamespace()

    async def build_follow_up_messages(**kwargs):
        sequence.append(("build_context", kwargs))
        return [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Generated answer"},
        ]

    async def generate_follow_up_prompts(**kwargs):
        sequence.append(("generate", kwargs))
        return [
            {
                "title": "Draft next reply?",
                "message": "**draft** the next reply?",
            }
        ]

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.build_slack_follow_up_messages", build_follow_up_messages)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.generate_slack_follow_up_prompts", generate_follow_up_prompts
    )

    handler = SlackAgentTurnHandler(
        runtime_factory=Runtime,
        tenant_id="tenant-a",
        slack_client=AssistantSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_message_turn())

    assert [name for name, _ in sequence] == [
        "prompts",
        "title",
        "status",
        "bridge",
        "status",
        "status",
        "build_context",
        "generate",
        "prompts",
    ]
    assert sequence[4] == (
        "status",
        {
            "channel_id": "D123",
            "thread_ts": "1737678000.123456",
            "status": "Checking tenant tools...",
        },
    )
    assert sequence[-2] == (
        "generate",
        {
            "tenant_id": "tenant-a",
            "agent_id": "agent-db-main",
            "conversation_id": "conv-slack-thread",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "Generated answer"},
            ],
        },
    )
    assert sequence[-1] == (
        "prompts",
        {
            "channel_id": "D123",
            "thread_ts": "1737678000.123456",
            "title": "Recommended next prompts",
            "prompts": [
                {
                    "title": "Draft next reply?",
                    "message": "**draft** the next reply?",
                },
            ],
        },
    )


async def test_slack_turn_handler_does_not_claim_blank_lifecycle_turn(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_or_create_conversation_by_origin",
        get_or_create_conversation_by_origin,
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_blank_assistant_turn())

    assert captured == {
        "binding_lookup": {
            "tenant_id": "tenant-a",
            "slack_team_id": "T123",
            "slack_channel_id": "D123",
            "slack_thread_ts": "1737678000.123456",
        }
    }


@pytest.mark.parametrize("link_failure", [False, True])
async def test_slack_turn_handler_claims_active_assistant_context_lifecycle_turn(monkeypatch, link_failure) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            captured["binding_lookup"] = kwargs
            return None

        async def get_or_create_thread_binding(self, **kwargs):
            captured["created_binding"] = kwargs
            return SimpleNamespace(conversation_id=kwargs["conversation_id"]), True

    class Bridge:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("context-only lifecycle turns must not invoke the runtime bridge")

    async def resolve_agent(_agent_ref):
        return "agent-db"

    async def get_or_create_conversation_by_origin(**kwargs):
        captured["conversation"] = kwargs
        return SimpleNamespace(id="conv-new"), True

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_or_create_conversation_by_origin",
        get_or_create_conversation_by_origin,
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    slack_client = FakeSlackClient()
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.deployment_settings.WEB_BASE_URL", "https://{tenant}.example.test"
    )
    if link_failure:
        from slack_sdk.errors import SlackApiError
        from slack_sdk.web.slack_response import SlackResponse

        async def fail_link(**kwargs):
            slack_client.messages.append(kwargs)
            raise SlackApiError(
                "service unavailable",
                SlackResponse(
                    client=None,
                    http_verb="POST",
                    api_url="https://slack.com/api/chat.postMessage",
                    req_args={},
                    data={"ok": False, "error": "service_unavailable"},
                    headers={},
                    status_code=503,
                ),
            )

        slack_client.chat_postMessage = fail_link
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_assistant_context_turn())

    assert slack_client.messages == [
        {
            "channel": "D123",
            "thread_ts": "1737678000.123456",
            "text": "<https://tenant-a.example.test/agent/c/conv-new|Open conversation in the app>",
            "metadata": {"event_type": "agentflow_notice", "event_payload": {}},
            "unfurl_links": False,
            "unfurl_media": False,
        }
    ]
    assert slack_client.conversations_info_calls == [{"channel": "C999"}]
    assert captured["conversation"]["origin_metadata"]["assistant_context"] == {"channel_id": "C999", "team_id": "T123"}
    active_ref = next(
        ref for ref in captured["conversation"]["context_refs"] if ref.get("relationship") == "active_context"
    )
    assert active_ref == {
        "ref_system": "slack",
        "ref_type": "public_channel",
        "ref_id": "C999",
        "relationship": "active_context",
        "label": "sales",
        "metadata": {
            "team_id": "T123",
            "conversation_id": "C999",
            "conversation_type": "public_channel",
            "assistant_thread_channel_id": "D123",
            "assistant_thread_ts": "1737678000.123456",
            "assistant_thread_message_ts": "1737678000.123456",
            "source": "assistant_context",
            "access_checked": True,
            "channel_name": "sales",
        },
    }
    assert captured["created_binding"]["extra_metadata"] == {
        "origin_id": "slack:T123:D123:1737678000.123456",
        "route": "assistant_thread_context_changed",
        "assistant_context": {"channel_id": "C999", "team_id": "T123"},
    }
    assert captured["grant"]["conversation_id"] == "conv-new"


async def test_slack_turn_handler_patches_assistant_context_after_binding_claim_race(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return None

        async def get_or_create_thread_binding(self, **kwargs):
            captured["existing_binding_after_race"] = kwargs
            return SimpleNamespace(conversation_id="conv-existing"), False

        async def update_thread_binding_metadata(self, **kwargs):
            captured["binding_update"] = kwargs
            return SimpleNamespace(conversation_id="conv-existing")

    class Bridge:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("context-only lifecycle turns must not invoke the runtime bridge")

    async def get_or_create_conversation_by_origin(**kwargs):
        captured["conversation"] = kwargs
        return SimpleNamespace(id="conv-new"), True

    async def upsert_grant(**kwargs):
        captured["grant"] = kwargs
        return SimpleNamespace()

    async def resolve_agent(_agent_ref):
        return "agent-main"

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_or_create_conversation_by_origin",
        get_or_create_conversation_by_origin,
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_assistant_context_turn())

    assert captured["binding_update"] == {
        "tenant_id": "tenant-a",
        "slack_team_id": "T123",
        "slack_channel_id": "D123",
        "slack_thread_ts": "1737678000.123456",
        "extra_metadata": {"assistant_context": {"channel_id": "C999", "team_id": "T123"}},
        "last_slack_message_ts": "1737678000.123456",
    }
    assert captured["grant"]["conversation_id"] == "conv-existing"


async def test_slack_turn_handler_rehydrates_stored_assistant_context_for_message(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(
                conversation_id="conv-slack-thread",
                extra_metadata={
                    "route": "message.im",
                    "assistant_context": {"channel_id": "C999", "team_id": "T123"},
                },
            )

        async def update_thread_binding_metadata(self, **kwargs):
            raise AssertionError("unchanged accessible stored context should not rewrite binding metadata")

    class Runtime:
        def __init__(self, **kwargs) -> None:
            self.last_conversation_id = None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["bridge_turn"] = turn
            captured["conversation_id"] = conversation_id

    async def sync_context_refs(**kwargs):
        captured["sync_context_refs"] = kwargs

    async def upsert_grant(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.sync_context_refs", sync_context_refs)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        runtime_factory=Runtime,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_message_turn())

    assert slack_client.conversations_info_calls == [{"channel": "C999"}]
    assert captured["conversation_id"] == "conv-slack-thread"
    bridge_turn = captured["bridge_turn"]
    assert bridge_turn.assistant_context.channel_id == "C999"
    assert bridge_turn.origin_metadata["assistant_context"] == {"channel_id": "C999", "team_id": "T123"}
    assert any(ref.get("relationship") == "active_context" for ref in bridge_turn.context_refs)
    assert captured["sync_context_refs"]["conversation_id"] == "conv-slack-thread"
    assert any(ref.get("relationship") == "active_context" for ref in captured["sync_context_refs"]["context_refs"])


async def test_slack_turn_handler_clears_inaccessible_stored_assistant_context(monkeypatch) -> None:
    captured: dict[str, object] = {}
    calls: list[str] = []
    logs: list[dict[str, object]] = []

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(
                conversation_id="conv-slack-thread",
                extra_metadata={
                    "route": "message.im",
                    "assistant_context": {"channel_id": "C999", "team_id": "T123"},
                },
            )

        async def update_thread_binding_metadata(self, **kwargs):
            calls.append("binding_update")
            captured["binding_update"] = kwargs
            return SimpleNamespace(conversation_id="conv-slack-thread")

    class Runtime:
        def __init__(self, **kwargs) -> None:
            self.last_conversation_id = None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            pass

        async def handle_turn(self, turn, *, attachment_ids=None, conversation_id=None) -> None:
            captured["bridge_turn"] = turn

    async def sync_context_refs(**kwargs):
        calls.append("sync_context_refs")
        captured["sync_context_refs"] = kwargs

    async def upsert_grant(**kwargs):
        return SimpleNamespace()

    def log_info(message, *, event=None, data=None):
        logs.append({"message": message, "event": event, "data": data})

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.sync_context_refs", sync_context_refs)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.logger.info", log_info)

    slack_client = FakeSlackClient()
    slack_client.conversations = {}
    handler = SlackAgentTurnHandler(
        runtime_factory=Runtime,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(_message_turn())

    bridge_turn = captured["bridge_turn"]
    assert bridge_turn.assistant_context is None
    assert all(ref.get("relationship") != "active_context" for ref in bridge_turn.context_refs)
    assert all(ref.get("relationship") != "active_context" for ref in captured["sync_context_refs"]["context_refs"])
    assert captured["binding_update"]["extra_metadata"] == {"assistant_context": None}
    assert calls == ["binding_update", "sync_context_refs"]
    assert any(
        log["event"] == "slack_assistant_context_inaccessible"
        and log["data"]["active_channel_id"] == "C999"
        and log["data"]["slack_error"] == "channel_not_found"
        for log in logs
    )
    assert any(
        log["event"] == "slack_assistant_context_cleared"
        and log["data"]["active_channel_id"] == "C999"
        and log["data"]["reason"] == "active_context_ref_unavailable"
        for log in logs
    )


async def test_slack_turn_handler_does_not_sync_context_refs_when_binding_context_update_fails(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(
                conversation_id="conv-slack-thread",
                extra_metadata={
                    "route": "message.im",
                    "assistant_context": {"channel_id": "C999", "team_id": "T123"},
                },
            )

        async def update_thread_binding_metadata(self, **kwargs):
            captured["binding_update"] = kwargs
            raise RuntimeError("binding metadata write failed")

    async def sync_context_refs(**kwargs):
        raise AssertionError("context refs must not sync after binding metadata persistence fails")

    async def upsert_grant(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.sync_context_refs", sync_context_refs)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    slack_client = FakeSlackClient()
    slack_client.conversations = {}
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    with pytest.raises(RuntimeError, match="binding metadata write failed"):
        await handler.handle_turn(_message_turn())

    assert captured["binding_update"]["extra_metadata"] == {"assistant_context": None}


async def test_slack_turn_handler_rejects_malformed_stored_assistant_context_before_sync(monkeypatch) -> None:
    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return SimpleNamespace(
                conversation_id="conv-slack-thread",
                extra_metadata={
                    "route": "message.im",
                    "assistant_context": {"channel_id": "C999\n", "team_id": "T123"},
                },
            )

    async def sync_context_refs(**kwargs):
        raise AssertionError("malformed assistant context must not reach context ref sync")

    async def upsert_grant(**kwargs):
        raise AssertionError("malformed assistant context must fail before thread grants")

    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.sync_context_refs", sync_context_refs)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    with pytest.raises(ValueError, match="assistant_context.channel_id"):
        await handler.handle_turn(_message_turn())

    assert slack_client.conversations_info_calls == []


async def test_assistant_context_ref_reraises_unexpected_slack_lookup_errors() -> None:
    class BrokenSlackClient:
        async def conversations_info(self, **kwargs):
            raise RuntimeError("socket timeout")

    with pytest.raises(SlackStreamError, match="socket timeout"):
        await _assistant_context_ref(
            slack_client=BrokenSlackClient(),
            turn=_message_turn(),
            context=SlackAssistantContext(channel_id="C999", team_id="T123"),
        )


@pytest.mark.parametrize("channel_id,channel_name", [("D123", None), ("C999", "sales"), ("C404", None)])
async def test_slack_turn_handler_claims_thread_binding_before_first_turn(
    monkeypatch, channel_id, channel_name
) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_or_create_conversation_by_origin",
        get_or_create_conversation_by_origin,
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    normalized_turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message" if channel_id == "D123" else "app_mention",
                "channel": channel_id,
                "channel_type": "im" if channel_id == "D123" else "channel",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert normalized_turn is not None
    slack_client = FakeSlackClient()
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
        runtime_factory=Runtime,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_turn(turn)

    assert captured["conversation_id"] == "conv-new"
    assert slack_client.conversations_info_calls == ([] if channel_id == "D123" else [{"channel": channel_id}])
    assert captured["conversation"] == {
        "owner_user_id": _CANONICAL_ALICE_ID,
        "origin_type": "slack_thread",
        "origin_id": handler._runtime_turn(turn).origin_id,
        "title": "hello",
        "agent_id": "agent-db",
        "origin_metadata": {
            **normalized_turn.origin_metadata,
            "slack_bot_id": str(handler._integration_service.bot_id),
            **({"channel_name": channel_name} if channel_name else {}),
        },
        "context_refs": [dict(ref) for ref in turn.context_refs],
    }
    assert captured["created_binding"] == {
        "tenant_id": "tenant-a",
        "slack_team_id": "T123",
        "slack_channel_id": channel_id,
        "slack_thread_ts": "1737678000.123456",
        "conversation_id": "conv-new",
        "created_by_slack_user_id": "U123",
        "created_by_user_id": _CANONICAL_ALICE_ID,
        "extra_metadata": {"origin_id": turn.origin_id, "route": turn.route},
    }
    assert captured["grant"]["conversation_id"] == "conv-new"


async def test_slack_regenerate_redispatches_with_marker(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_conversation_part", get_conversation_part
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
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
    assert fresh_message_id.startswith(f"slack-bot:{handler._integration_service.bot_id}:slack_msg_")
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
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_conversation_part", get_conversation_part
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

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
        runtime_factory=AgentFlowChannelRuntimeService,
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
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_conversation_part", get_conversation_part
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", upsert_grant)

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FailingUpdateClient(),
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    assert captured.get("ran") is True


@pytest.mark.parametrize("saved_output_failure", [False, True])
async def test_slack_regenerate_restores_interrupted_notice_on_pre_stream_failure(
    monkeypatch, saved_output_failure
) -> None:
    """A failure after the notice is disabled but before the bridge streams must not strand the user.

    The grant step raises here (standing in for any pre-stream throw: grant, runtime build, or
    turn build). The user would otherwise be left on a permanently-stuck "Regenerating…" notice
    with no terminal state, so the handler re-posts an actionable interrupted notice whose
    Regenerate button targets the still-live original part.
    """

    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_conversation_part", get_conversation_part
    )
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.upsert_grant", failing_grant)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    if saved_output_failure:
        from unittest.mock import AsyncMock

        from agentflow_core.slack.agent_bridge import SlackOutputDeliveryError

        monkeypatch.setattr(
            handler, "_run_regenerate_rerun", AsyncMock(side_effect=SlackOutputDeliveryError("Saved output"))
        )
        with pytest.raises(SlackOutputDeliveryError, match="Saved output"):
            await handler.handle_regenerate(_regenerate_action())
        assert slack_client.messages == []  # The bridge already reported saved output; never offer another paid rerun.
        return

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
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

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

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_conversation_part", get_conversation_part
    )

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    assert slack_client.updates[0]["text"] == REGENERATE_ALREADY_UPDATED_TEXT


async def test_slack_regenerate_handles_missing_thread_binding(monkeypatch) -> None:
    class LinkedIntegrationService(FakeIntegrationService):
        async def find_user_link_by_slack_user(self, tenant_id, slack_team_id, slack_user_id):
            return SimpleNamespace(principal_id=_CANONICAL_ALICE_ID, email="alice@example.com", display_name="Alice")

        async def get_thread_binding(self, **kwargs):
            return None

    class Bridge:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("regenerate must not run without a thread binding")

    async def fail_fetch(_part_id):
        raise AssertionError("part fetch must not run without a thread binding")

    monkeypatch.setattr("agentflow_core.slack.turn_handler.SlackAgentBridge", Bridge)
    monkeypatch.setattr("agentflow_core.slack.turn_handler.ConversationService.get_conversation_part", fail_fetch)

    slack_client = FakeSlackClient()
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack_client,
        integration_service=LinkedIntegrationService(),
    )

    await handler.handle_regenerate(_regenerate_action())

    assert slack_client.updates[0]["text"].startswith("I couldn't regenerate")


async def test_slack_turn_handler_rejects_mismatched_origin_id_before_claim(monkeypatch) -> None:
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_or_create_conversation_by_origin",
        _unexpected_conversation_create,
    )

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=FakeIntegrationService(),
    )
    turn = replace(_message_turn(), origin_id="slack:T123:D123:forged")

    with pytest.raises(ValueError, match="origin_id"):
        await handler._claim_thread_conversation(
            turn, principal_id=_CANONICAL_ALICE_ID, agent_id="agent-db", slack_client=FakeSlackClient()
        )


async def test_slack_turn_handler_rejects_invalid_route_before_claim(monkeypatch) -> None:
    monkeypatch.setattr(
        "agentflow_core.slack.turn_handler.ConversationService.get_or_create_conversation_by_origin",
        _unexpected_conversation_create,
    )

    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=FakeIntegrationService(),
    )
    turn = replace(_message_turn(), route="forged.route")

    with pytest.raises(ValueError, match="route"):
        await handler._claim_thread_conversation(
            turn, principal_id=_CANONICAL_ALICE_ID, agent_id="agent-db", slack_client=FakeSlackClient()
        )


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "model_text"),
    [("request <!channel>", "/example request <!channel>"), ("", "/example")],
    ids=["with_arguments", "bare_command"],
)
async def test_command_creates_a_thread_anchor_without_republishing_private_command_text(text, model_text):
    from agentflow_core.slack.commands import SlackCommand
    from agentflow_core.slack.events import slack_origin_id

    client = SimpleNamespace(chat_postMessage=AsyncMock(return_value={"ok": True, "ts": "1700000000.000001"}))
    context = SimpleNamespace(is_mapped=True, slack_client=client)
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService, tenant_id="tenant-a", slack_client=client
    )
    handler._resolve_turn_context = AsyncMock(return_value=context)
    handler._handle_thread_turn = AsyncMock()
    turn = SlackCommand(
        invocation_id=uuid4(),
        api_app_id="ATEST",
        team_id="TTEST",
        channel_id="CTEST",
        user_id="UTEST",
        command="/example",
        text=text,
    ).to_turn()
    await handler.handle_turn(turn)
    client.chat_postMessage.assert_awaited_once_with(
        channel="CTEST",
        text="<@UTEST> started /example",
        unfurl_links=False,
        unfurl_media=False,
    )
    threaded, received_context = handler._handle_thread_turn.await_args.args
    assert received_context is context
    assert threaded.thread_ts == "1700000000.000001"
    assert threaded.text == model_text
    assert threaded.origin_id == slack_origin_id(team_id="TTEST", channel_id="CTEST", thread_ts=threaded.thread_ts)
    assert threaded.message_id == turn.message_id
    assert handler._handle_thread_turn.await_args.kwargs == {"binding": None}


@pytest.mark.parametrize(
    "mutation",
    [
        {"team_id": "TOTHER"},
        {"id": "UOTHER"},
        {"deleted": True},
        {"is_bot": True},
        {"is_restricted": True},
        {"is_ultra_restricted": True},
        {"is_app_user": True},
    ],
)
async def test_workspace_access_refuses_unverified_or_ineligible_members(monkeypatch, mutation):
    from agentflow_core.slack.workspace_access import SlackWorkspaceAccessService

    class MemberSlack(FakeSlackClient):
        async def users_info(self, **kwargs):
            assert kwargs == {"user": "U123"}
            return {
                "ok": True,
                "user": {
                    "id": "U123",
                    "team_id": "T123",
                    "deleted": False,
                    "is_bot": False,
                    "profile": {"real_name": "Alec"},
                    **mutation,
                },
            }

    monkeypatch.setattr(SlackWorkspaceAccessService, "enabled", AsyncMock(return_value=True))
    slack = MemberSlack()
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=slack,
        integration_service=FakeIntegrationService(),
    )
    await handler.handle_turn(_message_turn())
    assert len(slack.messages) == 1
    assert "Workspace bot access could not be verified" in slack.messages[0]["markdown_text"]
    assert "not linked" not in slack.messages[0]["markdown_text"]


@pytest.mark.parametrize(
    "bound,scopes,text,handled",
    [
        (False, ["channels:history"], "continue", False),
        (True, [], "continue", False),
        (True, ["channels:history", "app_mentions:read"], "<@UBOT> continue", False),
        (True, ["channels:history", "app_mentions:read"], "ask <@UOTHER> too", True),
    ],
)
async def test_thread_reply_gate_ignores_unclaimed_disabled_and_duplicate_mentions(bound, scopes, text, handled):
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev1",
            "event": {
                "type": "message",
                "channel_type": "channel",
                "channel": "C123",
                "thread_ts": "1700000000.1",
                "ts": "1700000001.1",
                "user": "U123",
                "text": text,
            },
        }
    )
    integration = SimpleNamespace(
        get_thread_binding=AsyncMock(return_value=SimpleNamespace(conversation_id="conv1") if bound else None),
        require_bot=AsyncMock(return_value=SimpleNamespace(bot_scopes=scopes)),
        get_installation=AsyncMock(return_value=SimpleNamespace(bot_user_id="UBOT")),
    )
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=integration,
    )
    handler._resolve_turn_context = AsyncMock(return_value=SimpleNamespace())
    handler._handle_thread_turn = AsyncMock()
    await handler.handle_turn(turn)
    assert handler._resolve_turn_context.await_count == int(handled)
    assert handler._handle_thread_turn.await_count == int(handled)


@pytest.mark.parametrize(("text", "route"), [("<@UBOT> which region?", "app_mention"), ("done", "message.thread")])
async def test_peer_turn_uses_its_own_identity_and_normal_addressing(text, route):
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "subtype": "bot_message",
                "channel_type": "group",
                "channel": "C123",
                "thread_ts": "1700000000.000001",
                "ts": "1700000001.000001",
                "user": "UPEER",
                "bot_id": "BPEER",
                "text": text,
            },
        }
    )
    peer = SimpleNamespace(id=uuid4(), name="Sender")
    integration = FakeIntegrationService()
    integration.get_thread_binding = AsyncMock(return_value=SimpleNamespace(conversation_id="conv1"))
    integration.require_bot = AsyncMock(
        return_value=SimpleNamespace(bot_scopes=["groups:history", "app_mentions:read"])
    )
    integration.get_installation = AsyncMock(return_value=SimpleNamespace(bot_user_id="UBOT"))
    integration.claim_peer_turn = AsyncMock(return_value=peer)
    handler = SlackAgentTurnHandler(
        runtime_factory=AgentFlowChannelRuntimeService,
        tenant_id="tenant-a",
        slack_client=FakeSlackClient(),
        integration_service=integration,
    )
    handler._handle_thread_turn = AsyncMock()
    await handler.handle_turn(turn)
    routed, context = handler._handle_thread_turn.await_args.args
    assert routed.route == route
    assert context.principal_user_id == slack_bot_identity("tenant-a", peer.id).user_id
    assert context.charged_principal_id == slack_bot_identity("tenant-a", integration.bot_id).user_id
    handler._build_runtime(context, peer_conversation_id="conv1")
