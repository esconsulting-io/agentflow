import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.endpoints import chat_preparation as prep_mod, detached_stream as det_mod, direct_runs as direct_run_mod
from framework.agents._models import ChatTurnResult
from framework.agents.agent import Agent
from framework.agents.message_seq import SEQ_KEY
from framework.context.tool_context import set_auth_principal
from framework.database.connection import tenant_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.memory.auto_recall import AutoRecallOutcome
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_part_id
from framework.services.runtime_resource_catalog import RuntimeResourceCatalog
from framework.tools.tool_manager import ToolManager
from tests.fixtures.nonpersistent_agent import nonpersistent_agent_admission
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.prompt_blocks import prompt_block_row
from tests.fixtures.request_lock import grant_request_lock
from tests.fixtures.root_turn import patch_root_turn_ownership
from tests.fixtures.settings import user_settings_fixture


@pytest.fixture(autouse=True)
def _no_stored_system_prompts(monkeypatch):
    monkeypatch.setattr(prep_mod, "core_memory_withdrawal_revision", AsyncMock(return_value="0"))
    monkeypatch.setattr(prep_mod, "load_conversation_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr("framework.agents._prompt_mixin.load_conversation_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr("framework.agents._prompt_mixin.load_latest_root_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "framework.agents._prompt_mixin.store_conversation_system_prompt",
        AsyncMock(side_effect=lambda _conversation_id, _scope_key, prompt: prompt),
    )


def _without_completion_instant(payloads: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """Drop each completion payload's ``completed_at``, failing if it is absent.

    The endpoint stamps when the tool finished so the outbox worker cannot date
    the row with its own apply time. That instant is a real clock reading and is
    pinned on its own in ``test_trace_duration_excludes_waiting.py``; the
    assertions here are about the status / error / output mapping, so they
    compare everything else exactly.
    """
    stripped: list[tuple[str, dict]] = []
    for handler_name, payload in payloads:
        remaining = dict(payload)
        datetime.fromisoformat(remaining.pop("completed_at"))
        stripped.append((handler_name, remaining))
    return stripped


TEST_USER = authenticated_principal_fixture(
    user_id="test-user",
    email="prompt.tester@example.com",
    tenant_name="contoso",
    name="Prompt Tester",
)


class _FakeLLMService:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.contexts: list[object] = []

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002
        context=None,
    ):
        self.prompts.append(messages[0]["content"])
        self.contexts.append(context)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="cold-start summary"))])


def _install_checkpoint_store(monkeypatch) -> dict[str, dict]:
    store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        store[conversation_id] = checkpoint
        return True

    async def _noop_update(conversation_id: str, **kwargs):  # noqa: ARG001
        return None

    async def _noop_add_event_part(**kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(ConversationService, "update_conversation", staticmethod(_noop_update))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_noop_add_event_part))
    return store


def _close_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
    coro.close()
    return None


def _empty_runtime_kwargs(request, **kwargs):  # noqa: ANN001, ARG001
    return {}


def _empty_request_context(**kwargs):  # noqa: ARG001
    return RuntimeContext(memory_enabled=True)


def _noop_schedule_memory_creation(
    conversation_id: str,
    user_id: str,
    tenant_name: str,
    agent_id: str | None = None,
) -> None:
    _ = (conversation_id, user_id, tenant_name, agent_id)
    return None


def _assert_non_stream_response(response: dict, *, conversation_id: str, message_id: str) -> None:
    assert response["events"] == []
    assert response["conversation_id"] == conversation_id
    assert response["message_id"] == message_id


def test_workflow_updated_context_uses_public_tool_result_events():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "success": True,
                    "message_id": "msg-1",
                    "provider_message_id": "provider-msg-1",
                    "thread_id": "thread-1",
                    "provider": "google",
                    "action_handle": {
                        "kind": "email_message",
                        "origin": "agent",
                        "message_id": "msg-1",
                        "thread_id": "thread-1",
                    },
                },
            },
            {
                "type": "delta",
                "content": {
                    "nested": {
                        "action_handle": {
                            "kind": "slack_message",
                            "conversation_id": "C123",
                            "ts": "1737678000.123456",
                        },
                    }
                },
            },
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={"assistant_message": "Sent."},
    )

    assert updated_context == {
        "steps": {
            "agent_send": {
                "kind": "email_message",
                "origin": "agent",
                "message_id": "msg-1",
                "thread_id": "thread-1",
                "action": {
                    "kind": "email_message",
                    "origin": "agent",
                    "message_id": "msg-1",
                    "thread_id": "thread-1",
                },
                "actions": [
                    {
                        "kind": "email_message",
                        "origin": "agent",
                        "message_id": "msg-1",
                        "thread_id": "thread-1",
                    }
                ],
                "output": "Sent.",
            }
        }
    }


def test_workflow_updated_context_requires_explicit_action_handle():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "success": True,
                    "message_id": "msg-1",
                    "thread_id": "thread-1",
                    "provider": "google",
                },
            }
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={},
    )

    assert updated_context == {}


def test_workflow_updated_context_accepts_email_action_handle_without_thread_id():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "email_message",
                        "origin": "agent",
                        "message_id": "msg-1",
                    },
                },
            }
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={"assistant_message": "Sent."},
    )

    assert updated_context == {
        "steps": {
            "agent_send": {
                "kind": "email_message",
                "origin": "agent",
                "message_id": "msg-1",
                "action": {
                    "kind": "email_message",
                    "origin": "agent",
                    "message_id": "msg-1",
                },
                "actions": [
                    {
                        "kind": "email_message",
                        "origin": "agent",
                        "message_id": "msg-1",
                    }
                ],
                "output": "Sent.",
            }
        }
    }


def test_workflow_updated_context_preserves_optional_email_provider_and_strips_unknown_fields():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "email_message",
                        "origin": "agent",
                        "provider": "google",
                        "message_id": "msg-1",
                        "thread_id": "thread-1",
                        "provider_message_id": "provider-msg-1",
                    },
                },
            }
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={},
    )

    assert updated_context["steps"]["agent_send"]["actions"] == [
        {
            "kind": "email_message",
            "origin": "agent",
            "provider": "google",
            "message_id": "msg-1",
            "thread_id": "thread-1",
        }
    ]


@pytest.mark.parametrize(
    "action_handle",
    [
        {
            "kind": "email_message",
            "origin": "agent",
            "message_id": " msg-1 ",
            "thread_id": "thread-1",
        },
        {
            "kind": "email_message",
            "origin": "agent",
            "message_id": "msg-1",
            "thread_id": " thread-1 ",
        },
        {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": " C123 ",
            "ts": "1737678000.123456",
        },
        {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "ts": "1737678000.123456",
            "scheduled_message_id": "",
        },
    ],
)
def test_workflow_updated_context_rejects_malformed_action_handle_ids(action_handle):
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[{"type": "delta", "content": {"action_handle": action_handle}}],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={"assistant_message": "Sent."},
    )

    assert updated_context == {"steps": {"agent_send": {"output": "Sent."}}}


def test_workflow_updated_context_accepts_scheduled_slack_action_handle():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "scheduled": True,
                        "scheduled_message_id": "Q123",
                        "scheduled_at": "2026-03-07T19:22:14Z",
                    },
                },
            }
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={},
    )

    assert updated_context == {
        "steps": {
            "agent_send": {
                "kind": "slack_message",
                "origin": "agent",
                "provider": "slack",
                "conversation_id": "C123",
                "scheduled": True,
                "scheduled_message_id": "Q123",
                "scheduled_at": "2026-03-07T19:22:14Z",
                "action": {
                    "kind": "slack_message",
                    "origin": "agent",
                    "provider": "slack",
                    "conversation_id": "C123",
                    "scheduled": True,
                    "scheduled_message_id": "Q123",
                    "scheduled_at": "2026-03-07T19:22:14Z",
                },
                "actions": [
                    {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "scheduled": True,
                        "scheduled_message_id": "Q123",
                        "scheduled_at": "2026-03-07T19:22:14Z",
                    }
                ],
            }
        }
    }


def test_workflow_updated_context_keeps_distinct_scheduled_slack_handles():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "scheduled": True,
                        "scheduled_message_id": scheduled_message_id,
                    },
                },
            }
            for scheduled_message_id in ("Q123", "Q456")
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={},
    )

    assert updated_context["steps"]["agent_send"]["actions"] == [
        {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "scheduled": True,
            "scheduled_message_id": "Q123",
        },
        {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "scheduled": True,
            "scheduled_message_id": "Q456",
        },
    ]


def test_workflow_updated_context_keeps_distinct_slack_messages_without_integration_uuid():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "ts": "1737678000.123456",
                        "integration_uuid": "old-workspace-a",
                    },
                },
            },
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "ts": "1737678000.654321",
                        "integration_uuid": "old-workspace-b",
                    },
                },
            },
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "ts": "1737678000.123456",
                        "integration_uuid": "old-workspace-c",
                    },
                },
            },
        ],
        origin_metadata={"node_key": "agent_send"},
        assistant_payload={},
    )

    assert updated_context["steps"]["agent_send"]["actions"] == [
        {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "ts": "1737678000.123456",
            "thread_ts": "1737678000.123456",
        },
        {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "ts": "1737678000.654321",
            "thread_ts": "1737678000.654321",
        },
    ]


def test_workflow_updated_context_rejects_padded_node_key():
    from app import agent_start_service as exec_mod

    updated_context = exec_mod._workflow_updated_context_from_events(
        events=[
            {
                "type": "delta",
                "content": {
                    "action_handle": {
                        "kind": "slack_message",
                        "origin": "agent",
                        "provider": "slack",
                        "conversation_id": "C123",
                        "ts": "1737678000.123456",
                    },
                },
            }
        ],
        origin_metadata={"node_key": " agent_send "},
        assistant_payload={"assistant_message": "Sent."},
    )

    assert updated_context == {}


async def test_prompt_block_sources_build_root_snapshot_only(monkeypatch):
    class _ParentAgent:
        name = "MainAgent"
        role = ExecutionType.AGENT
        _db_agent_id = "main-db-id"

    async def _fake_build_registered_prompt_blocks(agent_name, **_kwargs):
        return {f"{agent_name}_context": f"<{agent_name}_context />"}, [{"name": agent_name}]

    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)

    root_source = await prep_mod._build_prompt_block_sources_for_agent(
        _ParentAgent(),
        prompt_configs={},
        preload_only=False,
        label="test_prompt_blocks",
        db_prompt_blocks=[],
    )

    assert root_source == ({"MainAgent_context": "<MainAgent_context />"}, [{"name": "MainAgent"}])


async def test_chat_endpoint_preserves_agent_owned_prompt_blocks(monkeypatch):
    from app import agent_start_service as exec_mod

    # This prompt-ownership test has no persisted root system-event deliveries.
    monkeypatch.setattr(
        ConversationService, "get_root_deliverable_system_event_parts_after_seq", AsyncMock(return_value=[])
    )
    from tests.fixtures.root_memory_checkpoint import install_root_checkpoint_boundary

    checkpoint_store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, checkpoint_store, mock_agent_writer_fence=True)

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001
        yield (
            None,
            ChatTurnResult(
                content="Final answer.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _noop_persist_final_assistant_turn(self, **kwargs):  # noqa: ANN001, ARG001
        return None

    async def _noop_log_final_metrics(self, **kwargs):  # noqa: ANN001, ARG001
        return None

    fake_llm = _FakeLLMService()
    agent = Agent(
        name="TestAgent",
        llm_service=fake_llm,
        llm_config={"model": "openai/gpt-5.5"},
        keep_messages=2,
        max_turns=1,
    )
    agent._db_agent_id = "agent-db-id"
    monkeypatch.setattr("framework.agents.agent.get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        "framework.services.runtime_resource_catalog.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    prompt_context = RuntimeContext(
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        prompt_configs={"agent-db-id": {"block_ids": ["role"]}},
    )
    owned_role = prompt_block_row("role", owner_agent_id="agent-db-id", body="Only this agent's role.")
    prompt_rows = [
        owned_role,
        owned_role.model_copy(update={"owner_agent_id": "sibling-id", "body": "Only the sibling's role."}),
        owned_role.model_copy(update={"owner_agent_id": None, "body": "Shared role."}),
    ]

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        # The real initializer binds the acting user; the conversation's system-prompt scope is keyed by it.
        set_auth_principal(current_user)
        return user_settings_fixture(), agent

    async def _fake_resolve_or_create_conversation(**kwargs):  # noqa: ARG001
        return exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv_test",
                agent_id="agent-db-id",
                origin_type="user_chat",
                origin_metadata=None,
                metadata={},
                title="Existing Conversation",
            ),
        )

    async def _fake_rebuild_history(  # noqa: ARG001
        conversation_id,
        parent_call_id=None,
        min_seq=None,
        user_timezone=None,
        conversation=None,
    ):
        return [
            {"role": "user", "content": "u1", SEQ_KEY: 1},
            {"role": "assistant", "content": "a1", SEQ_KEY: 2},
            {"role": "user", "content": "u2", SEQ_KEY: 3},
            {"role": "assistant", "content": "a2", SEQ_KEY: 4},
            {"role": "user", "content": "u3", SEQ_KEY: 5},
        ]

    async def _fake_fetch_user_profile():
        return None

    async def _fake_load_prompt_configs(_user_id):  # noqa: ARG001
        return {}

    async def _fake_load_db_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return prompt_rows

    async def _fake_build_blocks(_agent_name, block_type="dynamic", **_kwargs):  # noqa: ARG001
        return {}

    built_prompt_block_messages: list[str | None] = []

    async def _fake_build_registered_prompt_blocks(_agent_name, **kwargs):  # noqa: ARG001
        from framework.prompts.db_blocks import filter_db_prompt_blocks_for_agent

        built_prompt_block_messages.append(kwargs["message"])
        return {}, filter_db_prompt_blocks_for_agent(
            prompt_rows,
            agent.name,
            owner_agent_id=agent._db_agent_id,
            include_unavailable=True,
        )

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user, **_kwargs):  # noqa: ARG001
        return []

    async def _fake_collect(gen, **_kwargs):
        async for event in gen:
            assert event.type is not EventType.ERROR, event.content
        return []

    async def _fake_try_acquire_request_lock(**kwargs):
        return await grant_request_lock(**kwargs)

    async def _fake_release_request_lock(*args, **kwargs):  # noqa: ARG001
        return None

    async def _fake_reserve_seq_and_persist_user_message(**kwargs):  # noqa: ARG001
        # The admitted message takes seq 6, after the rebuilt history.
        return 7, None

    async def _fake_reserve_conversation_part_seq_block(_conversation_id, *_args, **_kwargs):  # noqa: ANN001
        return 7

    monkeypatch.setattr(exec_mod, "_init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(exec_mod, "_resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    # Existing conversation (was_created=False) → the turn-serialization guard
    # runs; report no in-flight run so the turn proceeds.
    monkeypatch.setattr(exec_mod, "_active_conversation_run", AsyncMock(return_value=None))
    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_fake_rebuild_history))
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _noop_persist_final_assistant_turn)
    monkeypatch.setattr(Agent, "_log_final_metrics", _noop_log_final_metrics)
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.log_execution_metrics",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.record_agent_text_segment",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(exec_mod, "_existing_chat_response_payload", AsyncMock(return_value=None))
    monkeypatch.setattr(prep_mod, "_fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr(prep_mod, "_load_prompt_configs", _fake_load_prompt_configs)
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", _fake_load_db_prompt_blocks)
    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
    monkeypatch.setattr(prep_mod.prompt_block_registry, "build_blocks", _fake_build_blocks)
    from framework.execution import request_lock as request_dedup_module

    monkeypatch.setattr(prep_mod, "gather_authorized_attachment_contents", _fake_gather_authorized_attachment_contents)
    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(exec_mod, "resolve_requested_agent_knowledge_base_scope", AsyncMock(return_value=None))
    monkeypatch.setattr(exec_mod, "prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None))
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _fake_try_acquire_request_lock)
    monkeypatch.setattr(request_dedup_module, "_release_lock", _fake_release_request_lock)
    monkeypatch.setattr(prep_mod, "_reserve_seq_and_persist_user_message", _fake_reserve_seq_and_persist_user_message)
    monkeypatch.setattr(
        prep_mod.ConversationService,
        "reserve_conversation_part_seq_block",
        _fake_reserve_conversation_part_seq_block,
    )
    monkeypatch.setattr(exec_mod, "_build_runtime_kwargs", _empty_runtime_kwargs)
    monkeypatch.setattr(
        exec_mod,
        "prepare_prompt_guardrails",
        AsyncMock(return_value=GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(prep_mod, "_build_request_context", lambda **_kwargs: prompt_context)
    monkeypatch.setattr(exec_mod, "_agent_text_response_payload", AsyncMock(return_value={}))
    monkeypatch.setattr(exec_mod, "fire_and_forget", _close_fire_and_forget)
    monkeypatch.setattr("framework.agents.agent.fire_and_forget", _close_fire_and_forget)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", _noop_schedule_memory_creation)
    monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(prep_mod, "auto_recall_conversations", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "start_conversation_run",
        AsyncMock(return_value="run-rollout"),
    )
    patch_root_turn_ownership(monkeypatch, exec_mod)
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "settle_conversation_run",
        AsyncMock(return_value=None),
    )

    request = exec_mod.BaseAgentRequest(
        message="Need earlier context",
        model="bedrock/anthropic.claude-sonnet-5-5",
        conversation_id="conv-rollout",
        message_id="msg-rollout",
        stream=False,
    )
    with nonpersistent_agent_admission():
        response = await exec_mod.start_agent_chat(request, id="AnyAgent", current_user=TEST_USER, credentials=None)

    _assert_non_stream_response(response, conversation_id="conv_test", message_id="msg-rollout")
    # The conversation has no stored system prompt, so this request builds every block.
    assert built_prompt_block_messages == [None]
    system_prompt = agent._build_system_messages(request_context=prompt_context)[0]["content"]
    assert "Only this agent's role." in system_prompt
    assert "Only the sibling's role." not in system_prompt
    assert "Shared role." not in system_prompt
    assert fake_llm.prompts == []
    assert "conv_test" not in checkpoint_store


@pytest.fixture
async def chat_tenant():
    async with tenant_context("contoso"):
        yield


async def test_streaming_chat_holds_request_dedup_until_stream_finishes(monkeypatch, chat_tenant):
    from app import agent_start_service as exec_mod

    class _FakeStreamingAgent:
        name = "TestAgent"
        role = ExecutionType.AGENT
        tool_manager = ToolManager(agent_name=name)
        config = AgentConfig(
            name=name,
            keep_messages=5,
            memory_policy=MemoryPolicy(),
            kb_retrieval_options=KBRetrievalOptions(),
            retrieval_mode="both",
            llm_config={"model": "openai/gpt-5.5"},
        )
        _db_agent_id: str | None = None

        def resolve_selected_tool_names(self, selected_tools: list[str] | None, **_kwargs) -> set[str]:
            return set(selected_tools or ())

        async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:  # noqa: ARG002
            return frozenset()

        async def run(
            self,
            input: str,
            stream: bool,
            verbose: bool,
            call_id: str,
            conversation_id: str,
            message_id: str,
            conversation_history: list[dict],
            **kwargs,
        ):
            _ = (input, stream, verbose, call_id, conversation_id, message_id, conversation_history, kwargs)
            yield Event(type=EventType.DELTA, call_id=call_id, content="chunk-1", seq=10)
            yield Event(type=EventType.DELTA, call_id=call_id, content="chunk-2", seq=11)

    fake_agent = _FakeStreamingAgent()
    acquire_kwargs: dict | None = None
    release_calls: list[tuple[str, str, str]] = []

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), fake_agent

    class _FakeConversation:
        id = "conv_test"
        agent_id = "AnyAgent"
        origin_type = "user_chat"
        origin_metadata = None
        title = "Existing Conversation"
        metadata = {}

    async def _fake_resolve_or_create_conversation(**kwargs):  # noqa: ARG001
        return exec_mod.ConversationResolveResult(was_created=False, conversation=_FakeConversation())

    # Existing-conversation path triggers an Agent._rebuild_llm_history_from_parts
    # call. Without stubbing it the test reaches the real PostgreSQL session and
    # picks up cross-event-loop asyncpg connections leaked by earlier tests in
    # the suite, manifesting as a flaky "attached to a different loop" failure.
    async def _fake_rebuild_history(  # noqa: ARG001
        conversation_id,
        parent_call_id=None,
        min_seq=None,
        user_timezone=None,
        conversation=None,
    ):
        return []

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_fake_rebuild_history))

    async def _fake_fetch_user_profile():
        return None

    async def _fake_load_prompt_configs(_user_id):  # noqa: ARG001
        return {}

    async def _fake_load_db_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return []

    async def _fake_build_blocks(_agent_name, block_type="dynamic", **_kwargs):  # noqa: ARG001
        return {}

    async def _fake_build_registered_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return {}, []

    async def _fake_load_db_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return []

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user, **_kwargs):  # noqa: ARG001
        return []

    async def _fake_try_acquire_request_lock(**kwargs):  # noqa: ARG001
        nonlocal acquire_kwargs
        acquire_kwargs = kwargs
        return await grant_request_lock(**kwargs)

    async def _fake_release_request_lock(tenant_id, conversation_id, message_id, *, owner_token):  # noqa: ARG001
        release_calls.append((tenant_id, conversation_id, message_id))

    async def _fake_reserve_seq_and_persist_user_message(**kwargs):  # noqa: ARG001
        return 0, None

    async def _fake_reserve_conversation_part_seq_block(_conversation_id, *_args, **_kwargs):  # noqa: ANN001
        return 0

    async def _fake_try_acquire_sse_slot(**_kwargs):
        return Mock()

    sse_kwargs: dict = {}

    def _identity_sse_response(event_generator, **kwargs):
        sse_kwargs.update(kwargs)
        return event_generator

    monkeypatch.setattr(exec_mod, "_init_authenticated_request", _fake_init_authenticated_request)
    bind_kb_scope = AsyncMock()
    monkeypatch.setattr(exec_mod, "bind_knowledge_base_scope_authority", bind_kb_scope)
    monkeypatch.setattr(exec_mod, "_resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    monkeypatch.setattr(exec_mod, "_existing_chat_response_payload", AsyncMock(return_value=None))
    monkeypatch.setattr(prep_mod, "_fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr(prep_mod, "_load_prompt_configs", _fake_load_prompt_configs)
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", _fake_load_db_prompt_blocks)
    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
    monkeypatch.setattr(prep_mod.prompt_block_registry, "build_blocks", _fake_build_blocks)
    from framework.execution import request_lock as request_dedup_module

    monkeypatch.setattr(prep_mod, "gather_authorized_attachment_contents", _fake_gather_authorized_attachment_contents)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _fake_try_acquire_request_lock)
    monkeypatch.setattr(request_dedup_module, "_release_lock", _fake_release_request_lock)
    monkeypatch.setattr(prep_mod, "_reserve_seq_and_persist_user_message", _fake_reserve_seq_and_persist_user_message)
    monkeypatch.setattr(
        prep_mod.ConversationService,
        "reserve_conversation_part_seq_block",
        _fake_reserve_conversation_part_seq_block,
    )
    monkeypatch.setattr(exec_mod, "_build_runtime_kwargs", _empty_runtime_kwargs)
    monkeypatch.setattr(
        exec_mod,
        "prepare_prompt_guardrails",
        AsyncMock(return_value=GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(prep_mod, "_build_request_context", _empty_request_context)
    monkeypatch.setattr(det_mod.agent_chat_runtime, "schedule_memory_creation", _noop_schedule_memory_creation)
    monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(prep_mod, "auto_recall_conversations", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "start_conversation_run",
        AsyncMock(return_value="run-stream-dedup"),
    )
    patch_root_turn_ownership(monkeypatch, exec_mod)
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "settle_conversation_run",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", _fake_try_acquire_sse_slot)
    monkeypatch.setattr(det_mod, "create_sse_response", _identity_sse_response)
    # Continuation path runs the turn-serialization guard; no run is in flight.
    monkeypatch.setattr(exec_mod, "_active_conversation_run", AsyncMock(return_value=None))

    request = exec_mod.BaseAgentRequest(
        message="Need earlier context",
        conversation_id="conv-stream-dedup",
        message_id="msg-stream-dedup",
        stream=True,
    )
    event_generator = await exec_mod.start_agent_chat(request, id="AnyAgent", current_user=TEST_USER, credentials=None)

    # Scope enforcement completes before the SSE generator can emit stream_accepted.
    bind_kb_scope.assert_awaited_once()
    # Lock should be held while the stream is still in flight.
    assert release_calls == []
    assert acquire_kwargs is not None
    assert acquire_kwargs["ttl_sec"] == exec_mod.DEFAULT_SSE_CONNECTION_TIMEOUT

    chunks = []
    async for chunk in event_generator:
        chunks.append(chunk)

    progress_chunks = [
        chunk
        for chunk in chunks
        if chunk.get("type") == "delta"
        and isinstance(chunk.get("content"), dict)
        and chunk["content"].get("type") == "tool_progress"
    ]
    assert progress_chunks
    assert all(chunk["metadata"]["show_in_timeline"] is False for chunk in progress_chunks)
    assert all(chunk["metadata"]["show_in_panel"] is False for chunk in progress_chunks)

    non_progress_chunks = [
        chunk
        for chunk in chunks
        if chunk.get("type") != "delta"
        or not isinstance(chunk.get("content"), dict)
        or chunk["content"].get("type") != "tool_progress"
    ]

    assert not [chunk.get("content") for chunk in non_progress_chunks if chunk["type"] == "error"]
    assert [chunk["type"] for chunk in non_progress_chunks] == [
        "stream_accepted",
        "stream_run_started",
        "delta",
        "delta",
    ]
    accepted_event = non_progress_chunks[0]
    assert accepted_event["type"] == "stream_accepted"
    assert accepted_event["content"] == {
        "conversation_id": "conv_test",
        "message_id": "msg-stream-dedup",
        "recovery_stream": "/api/v1/conversations/conv_test/stream",
    }
    # The accepted event carried no run id (row created later); the follow-up
    # stream_run_started relays it once start_conversation_run returns.
    run_started_event = non_progress_chunks[1]
    assert run_started_event["type"] == "stream_run_started"
    assert (
        run_started_event["content"]["conversation_run_id"]
        == exec_mod.agent_chat_runtime.start_conversation_run.await_args.kwargs["run_id"]
    )
    assert [(chunk["type"], chunk["content"]) for chunk in non_progress_chunks[2:]] == [
        ("delta", "chunk-1"),
        ("delta", "chunk-2"),
    ]
    # The conversation-turn serialization lock is released once the run row
    # exists (right after ``start_conversation_run`` in the detached task); the
    # per-turn dedup lock is released only when the stream finishes.
    assert release_calls == [
        ("contoso", "conv_test", exec_mod.CONVERSATION_TURN_LOCK_MESSAGE),
        ("contoso", "conv-stream-dedup:agent:AnyAgent", "msg-stream-dedup"),
    ]


async def test_direct_tool_persisting_stream_marks_end_error_result_failed(monkeypatch):
    from framework.models.executable import Event
    from framework.services.outbox_handler_names import HANDLER_COMPLETE_EXECUTION_PART

    payloads: list[tuple[str, dict]] = []

    async def _fake_enqueue(handler_name, payload):
        payloads.append((handler_name, payload))
        return "outbox_row"

    async def _events():
        yield Event.end(
            call_id="tool_1",
            root_call_id="tool_1",
            result={"success": False, "error_message": "malformed output", "error_type": "ToolError"},
            seq=7,
        )

    monkeypatch.setattr(direct_run_mod, "enqueue_outbox", _fake_enqueue)

    events = [
        event
        async for event in direct_run_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        )
    ]

    assert len(events) == 1
    assert _without_completion_instant(payloads) == [
        (
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": build_execution_part_id("conv_tool", "tool_1"),
                "output_data": {"success": False, "error_message": "malformed output", "error_type": "ToolError"},
                "error_info": {"error_type": "ToolError", "error_message": "malformed output"},
                "status": "failed",
            },
        )
    ]


async def test_direct_tool_persisting_stream_preserves_error_message_success_payload(monkeypatch):
    from framework.models.executable import Event
    from framework.services.outbox_handler_names import HANDLER_COMPLETE_EXECUTION_PART

    payloads: list[tuple[str, dict]] = []
    result = {"data": [1], "error_message": "2 of 10 fetches failed", "error_type": "PartialFetchWarning"}

    async def _fake_enqueue(handler_name, payload):
        payloads.append((handler_name, payload))
        return "outbox_row"

    async def _events():
        yield Event.end(
            call_id="tool_1",
            root_call_id="tool_1",
            result=result,
            seq=7,
        )

    monkeypatch.setattr(direct_run_mod, "enqueue_outbox", _fake_enqueue)

    events = [
        event
        async for event in direct_run_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        )
    ]

    assert len(events) == 1
    assert _without_completion_instant(payloads) == [
        (
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": build_execution_part_id("conv_tool", "tool_1"),
                "output_data": result,
                "error_info": None,
                "status": "completed",
            },
        )
    ]


async def test_direct_tool_persisting_stream_completes_failed_row_for_invalid_terminal_metadata(monkeypatch):
    from framework.models.executable import Event, EventMetadata
    from framework.services.outbox_handler_names import HANDLER_COMPLETE_EXECUTION_PART

    payloads: list[tuple[str, dict]] = []

    async def _fake_enqueue(handler_name, payload):
        payloads.append((handler_name, payload))
        return "outbox_row"

    async def _events():
        yield Event.end(
            call_id="tool_1",
            root_call_id="tool_1",
            result={"ok": True},
            metadata=EventMetadata(additional_data={"terminal_outcome": "legacy_vendor_value"}),
            seq=7,
        )

    monkeypatch.setattr(direct_run_mod, "enqueue_outbox", _fake_enqueue)

    with pytest.raises(ValueError, match="Unsupported terminal outcome"):
        async for _event in direct_run_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        ):
            pass

    assert _without_completion_instant(payloads) == [
        (
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": build_execution_part_id("conv_tool", "tool_1"),
                "output_data": None,
                "error_info": {
                    "error_type": "ValueError",
                    "error_message": "We couldn't complete your request. Please try again.",
                    "error_source": "agentflow",
                    "error_category": "internal_error",
                    "retryable": True,
                    "request_id": "tool_1",
                },
                "status": "failed",
            },
        )
    ]


async def test_direct_tool_persisting_stream_records_cancellation_terminal_metadata(monkeypatch):
    from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
    from framework.services.outbox_handler_names import HANDLER_COMPLETE_EXECUTION_PART

    payloads: list[tuple[str, dict]] = []

    async def _fake_enqueue(handler_name, payload):
        payloads.append((handler_name, payload))
        return "outbox_row"

    async def _events():
        if False:
            yield None
        raise asyncio.CancelledError()

    monkeypatch.setattr(direct_run_mod, "enqueue_outbox", _fake_enqueue)

    with pytest.raises(asyncio.CancelledError):
        async for _event in direct_run_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        ):
            pass

    assert _without_completion_instant(payloads) == [
        (
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": build_execution_part_id("conv_tool", "tool_1"),
                "output_data": {
                    "cancelled": True,
                    "status": "cancelled",
                    "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                },
                "error_info": None,
                "status": "cancelled",
                "extra_metadata": {"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED},
            },
        )
    ]


async def test_direct_tool_persisting_stream_does_not_yield_terminal_event_when_completion_is_not_durable(
    monkeypatch,
):
    from framework.models.executable import Event

    async def _failing_enqueue(_handler_name, _payload):
        raise RuntimeError("database unavailable")

    async def _events():
        yield Event.end(call_id="tool_1", root_call_id="tool_1", result={"ok": True}, seq=7)

    monkeypatch.setattr(direct_run_mod, "enqueue_outbox", _failing_enqueue)

    events = []
    with pytest.raises(RuntimeError, match="durably complete direct tool execution"):
        async for event in direct_run_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        ):
            events.append(event)

    assert events == []
