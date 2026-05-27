from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.middleware.auth0_middleware import Auth0User
from framework.agents.agent import Agent

pytestmark = pytest.mark.unit

TEST_USER = Auth0User(
    auth0_user_id="test-user",
    email="prompt.tester@example.com",
    tenant_name="syncly",
    name="Prompt Tester",
)


class _FakeAgent:
    def __init__(self) -> None:
        self.name = "TestAgent"
        self.config_as_json = None
        self._db_agent_id: str | None = None
        self.last_allow_background_cold_start_summary: bool | None = None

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
        _ = (input, stream, verbose, call_id, conversation_id, message_id, conversation_history)
        self.last_allow_background_cold_start_summary = kwargs["allow_background_cold_start_summary"]
        if False:
            yield None
        return


def _close_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
    coro.close()
    return None


def _empty_runtime_kwargs(request, **kwargs):  # noqa: ANN001, ARG001
    return {}


def _empty_request_context(**kwargs):  # noqa: ARG001
    return {}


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


@pytest.mark.asyncio
async def test_chat_endpoint_keeps_background_cold_start_disabled(monkeypatch):
    from app.endpoints import execution as exec_mod

    fake_agent = _FakeAgent()

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id):  # noqa: ARG001
        return {}, fake_agent

    async def _fake_resolve_or_create_conversation(**kwargs):  # noqa: ARG001
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(id="conv_test", origin_type="user_chat", metadata={}),
        )

    async def _fake_fetch_user_profile():
        return {}

    async def _fake_load_prompt_configs(_user_id):  # noqa: ARG001
        return {}

    async def _fake_build_blocks(_agent_name, block_type="dynamic", **_kwargs):  # noqa: ARG001
        return []

    async def _fake_build_registered_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return {}, []

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user):  # noqa: ARG001
        return []

    async def _fake_collect(gen):
        async for _ in gen:
            pass
        return []

    async def _fake_try_acquire_request_lock(**kwargs):  # noqa: ARG001
        return True

    async def _fake_release_request_lock(*args, **kwargs):  # noqa: ARG001
        return None

    async def _fake_reserve_seq_and_persist_user_message(**kwargs):  # noqa: ARG001
        return 0

    monkeypatch.setattr(exec_mod, "_init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(exec_mod, "_resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    monkeypatch.setattr(exec_mod, "_fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr(exec_mod, "_load_prompt_configs", _fake_load_prompt_configs)
    monkeypatch.setattr(exec_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
    monkeypatch.setattr(exec_mod.prompt_block_registry, "build_blocks", _fake_build_blocks)
    monkeypatch.setattr(exec_mod, "gather_authorized_attachment_contents", _fake_gather_authorized_attachment_contents)
    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _fake_try_acquire_request_lock)
    monkeypatch.setattr(exec_mod, "release_request_lock", _fake_release_request_lock)
    monkeypatch.setattr(exec_mod, "_reserve_seq_and_persist_user_message", _fake_reserve_seq_and_persist_user_message)
    monkeypatch.setattr(exec_mod, "_build_runtime_kwargs", _empty_runtime_kwargs)
    monkeypatch.setattr(exec_mod, "_build_request_context", _empty_request_context)
    monkeypatch.setattr(exec_mod, "_existing_chat_response_payload", AsyncMock(return_value=None))
    monkeypatch.setattr(exec_mod, "_agent_text_response_payload", AsyncMock(return_value={}))
    monkeypatch.setattr(exec_mod, "fire_and_forget", _close_fire_and_forget)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", _noop_schedule_memory_creation)
    monkeypatch.setattr(exec_mod, "recall_archival_for_memory_policy", AsyncMock(return_value=None))
    monkeypatch.setattr(exec_mod, "recall_conversations_for_memory_policy", AsyncMock(return_value=None))
    monkeypatch.setattr(
        exec_mod,
        "_start_conversation_run_best_effort",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(
        exec_mod,
        "_finish_conversation_run_best_effort",
        AsyncMock(return_value=None),
    )

    request = exec_mod.BaseAgentRequest(
        message="Need earlier context",
        conversation_id="conv-rollout",
        message_id="msg-rollout",
        stream=False,
    )
    response = await exec_mod.chat_with_agent(request, id="AnyAgent", current_user=TEST_USER, credentials=None)

    _assert_non_stream_response(response, conversation_id="conv_test", message_id="msg-rollout")
    assert fake_agent.last_allow_background_cold_start_summary is False


@pytest.mark.asyncio
async def test_streaming_chat_holds_request_dedup_until_stream_finishes(monkeypatch):
    from app.endpoints import execution as exec_mod

    class _FakeStreamingAgent:
        name = "TestAgent"
        config_as_json = None
        _db_agent_id: str | None = None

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
            yield {"type": "delta", "content": "chunk-1"}
            yield {"type": "delta", "content": "chunk-2"}

    fake_agent = _FakeStreamingAgent()
    acquire_kwargs: dict | None = None
    release_calls: list[tuple[str, str, str]] = []

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id):  # noqa: ARG001
        return {}, fake_agent

    class _FakeConversation:
        id = "conv_test"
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
        include_seq_map=False,
        min_seq=None,
        user_timezone=None,
    ):
        return ([], []) if include_seq_map else []

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_fake_rebuild_history))

    async def _fake_fetch_user_profile():
        return {}

    async def _fake_load_prompt_configs(_user_id):  # noqa: ARG001
        return {}

    async def _fake_build_blocks(_agent_name, block_type="dynamic", **_kwargs):  # noqa: ARG001
        return []

    async def _fake_build_registered_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return {}, []

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user):  # noqa: ARG001
        return []

    async def _fake_try_acquire_request_lock(**kwargs):  # noqa: ARG001
        nonlocal acquire_kwargs
        acquire_kwargs = kwargs
        return True

    async def _fake_release_request_lock(tenant_id, conversation_id, message_id, *, owner_token=None):  # noqa: ARG001
        release_calls.append((tenant_id, conversation_id, message_id))

    async def _fake_reserve_seq_and_persist_user_message(**kwargs):  # noqa: ARG001
        return 0

    async def _fake_try_acquire_sse_slot(**_kwargs):
        return True

    sse_kwargs: dict = {}

    def _identity_sse_response(event_generator, **kwargs):
        sse_kwargs.update(kwargs)
        return event_generator

    monkeypatch.setattr(exec_mod, "_init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(exec_mod, "_resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    monkeypatch.setattr(exec_mod, "_fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr(exec_mod, "_load_prompt_configs", _fake_load_prompt_configs)
    monkeypatch.setattr(exec_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
    monkeypatch.setattr(exec_mod.prompt_block_registry, "build_blocks", _fake_build_blocks)
    monkeypatch.setattr(exec_mod, "gather_authorized_attachment_contents", _fake_gather_authorized_attachment_contents)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _fake_try_acquire_request_lock)
    monkeypatch.setattr(exec_mod, "release_request_lock", _fake_release_request_lock)
    monkeypatch.setattr(exec_mod, "_reserve_seq_and_persist_user_message", _fake_reserve_seq_and_persist_user_message)
    monkeypatch.setattr(exec_mod, "_build_runtime_kwargs", _empty_runtime_kwargs)
    monkeypatch.setattr(exec_mod, "_build_request_context", _empty_request_context)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", _noop_schedule_memory_creation)
    monkeypatch.setattr(exec_mod, "recall_archival_for_memory_policy", AsyncMock(return_value=None))
    monkeypatch.setattr(exec_mod, "recall_conversations_for_memory_policy", AsyncMock(return_value=None))
    monkeypatch.setattr(
        exec_mod,
        "_start_conversation_run_best_effort",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(
        exec_mod,
        "_finish_conversation_run_best_effort",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(exec_mod, "try_acquire_sse_slot", _fake_try_acquire_sse_slot)
    monkeypatch.setattr(exec_mod, "create_sse_response", _identity_sse_response)

    request = exec_mod.BaseAgentRequest(
        message="Need earlier context",
        conversation_id="conv-stream-dedup",
        message_id="msg-stream-dedup",
        stream=True,
    )
    event_generator = await exec_mod.chat_with_agent(request, id="AnyAgent", current_user=TEST_USER, credentials=None)

    # Lock should be held while the stream is still in flight.
    assert release_calls == []
    assert acquire_kwargs is not None
    assert acquire_kwargs["ttl_sec"] == exec_mod.DEFAULT_SSE_CONNECTION_TIMEOUT
    assert sse_kwargs["cancel_on_disconnect"] is False

    chunks = []
    async for chunk in event_generator:
        chunks.append(chunk)

    assert chunks == [
        {"type": "delta", "content": "chunk-1"},
        {"type": "delta", "content": "chunk-2"},
    ]
    assert release_calls == [
        ("syncly", "conv-stream-dedup", "msg-stream-dedup"),
    ]


def test_derive_run_status_treats_root_end_error_result_as_failed():
    from app.endpoints import execution as exec_mod

    status, error_info = exec_mod._derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {
                    "result": {
                        "error_message": "tool failed before producing output",
                        "error_type": "ToolError",
                    }
                },
            }
        ],
        root_call_id="root_1",
    )

    assert status == "failed"
    assert error_info["error_type"] == "ToolError"


def test_derive_run_status_does_not_treat_business_error_message_field_as_failure():
    from app.endpoints import execution as exec_mod

    status, error_info = exec_mod._derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {"result": {"error_message": "stored CRM field value"}},
            }
        ],
        root_call_id="root_1",
    )

    assert status == "completed"
    assert error_info is None


def test_derive_run_status_ignores_child_end_error_when_root_completes():
    from app.endpoints import execution as exec_mod

    status, error_info = exec_mod._derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "tool_1",
                "parent_call_id": "root_1",
                "root_call_id": "root_1",
                "content": {"result": {"error_message": "child failed"}},
            },
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {"result": "handled"},
            },
        ],
        root_call_id="root_1",
    )

    assert status == "completed"
    assert error_info is None


@pytest.mark.asyncio
async def test_direct_tool_persisting_stream_marks_end_error_result_failed(monkeypatch):
    from app.endpoints import execution as exec_mod
    from framework.models.executable import Event
    from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART

    payloads: list[tuple[str, dict]] = []

    async def _fake_enqueue(handler_name, payload):
        payloads.append((handler_name, payload))
        return "outbox_row"

    async def _events():
        yield Event.end(
            call_id="tool_1",
            root_call_id="tool_1",
            result={"error_message": "malformed output", "error_type": "ToolError"},
            seq=7,
        )

    monkeypatch.setattr(exec_mod, "enqueue_outbox", _fake_enqueue)

    events = [
        event
        async for event in exec_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        )
    ]

    assert len(events) == 1
    assert payloads == [
        (
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": "tool_1",
                "output_data": {"error_message": "malformed output", "error_type": "ToolError"},
                "error_info": {"error_type": "ToolError", "error_message": "malformed output"},
                "status": "failed",
                "seq": 7,
            },
        )
    ]


@pytest.mark.asyncio
async def test_direct_tool_persisting_stream_does_not_yield_terminal_event_when_completion_is_not_durable(
    monkeypatch,
):
    from app.endpoints import execution as exec_mod
    from framework.models.executable import Event

    async def _failing_enqueue(_handler_name, _payload):
        raise RuntimeError("database unavailable")

    async def _events():
        yield Event.end(call_id="tool_1", root_call_id="tool_1", result={"ok": True}, seq=7)

    monkeypatch.setattr(exec_mod, "enqueue_outbox", _failing_enqueue)

    events = []
    with pytest.raises(RuntimeError, match="durably complete direct tool execution"):
        async for event in exec_mod._direct_tool_persisting_stream(
            event_generator=_events(),
            conversation_id="conv_tool",
            call_id="tool_1",
            execution_part_started=True,
        ):
            events.append(event)

    assert events == []
