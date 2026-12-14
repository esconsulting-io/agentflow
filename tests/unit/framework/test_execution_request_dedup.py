import asyncio
import contextlib
from datetime import datetime, timedelta
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock, call
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from app import (
    agent_chat_execution,
    agent_start_service as exec_mod,
    agent_tool_preflight,
    sub_agent_start_service as sub_start_mod,
)
from app.api_errors import ApiError
from app.endpoints import (
    chat_message_persistence,
    chat_preparation as prep_mod,
    chat_replay,
    detached_stream as det_mod,
    direct_runs as direct_run_mod,
    shared as shared_mod,
)
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    ATTACHMENT_REFERENCE_IDS_METADATA_KEY,
    AttachmentLinkingError,
    ConversationData,
    ConversationPartData,
)
from framework.evals.context import EvalChatContext
from framework.execution import request_lock as request_dedup_module
from framework.execution.request_lock import RequestLockLease, RequestLockUnavailable
from framework.execution.runtime_context import RuntimeContext
from framework.execution_contract import ExecutionType, build_execution_part_id
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.knowledge.automatic_search import AutomaticKnowledgeSearch
from framework.llm.reasoning import (
    ReasoningBudgetTooLargeError,
    ReasoningNotSupportedError,
)
from framework.memory.auto_recall import AutoRecallOutcome
from framework.models.agent_models import AgentConfig
from framework.models.executable import Event
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.services.artifact_service import ArtifactService
from framework.tools.tool_manager import ToolManager
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.request_lock import (
    TEST_LOCK_OWNER,
    grant_request_lock,
    record_request_lock_releases,
    request_lock_outcomes,
)
from tests.fixtures.root_turn import patch_root_turn_ownership
from tests.fixtures.settings import user_settings_fixture


def _patch_kb_search(monkeypatch: pytest.MonkeyPatch, search: Any) -> None:
    """Route chat's automatic KB search to ``search(kb_ids=, params=, limit=)``, which returns the fused result."""

    async def automatic(*, kb_ids, query, options, conversation_history):  # noqa: ANN001
        params = options.to_search_params(query=query, conversation_history=conversation_history)
        result = await search(kb_ids=kb_ids, params=params, limit=params.top_k)
        return AutomaticKnowledgeSearch({**result, "search_metadata": {}} if result["results"] else None, ())

    monkeypatch.setattr(prep_mod, "automatic_knowledge_search", automatic)


TEST_USER = authenticated_principal_fixture(
    user_id="test-user",
    email="prompt.tester@example.com",
    tenant_name="contoso",
    name="Prompt Tester",
)

TEST_MACHINE = authenticated_principal_fixture(
    user_id="test-user",
    tenant_name="contoso",
    name="Contoso API",
    principal_type="machine",
    token_scopes=["agentflow:agent:chat"],
)

FILE_1_ID = "11111111-1111-4111-8111-111111111111"
_SENT_AT = datetime(2026, 7, 15, 12, 0)


@pytest.fixture(autouse=True)
def _direct_run_authority(monkeypatch):
    monkeypatch.setattr(direct_run_mod, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(sub_start_mod, "get_database", AsyncMock(return_value=object()))
    # The replay/dedup tests own empty run records; persisted record contents
    # are covered by the workflow run integration tests.
    monkeypatch.setattr(ArtifactService, "list_approval_requests", AsyncMock(return_value=[]))
    monkeypatch.setattr(ArtifactService, "get_artifacts_by_conversation", AsyncMock(return_value=[]))
    monkeypatch.setattr(shared_mod.ConversationService, "get_conversation_parts", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.agent_chat_execution.prepare_prompt_guardrails", AsyncMock(return_value=GuardrailExecutionPlan())
    )
    # No conversation here has a stored system prompt.
    monkeypatch.setattr(prep_mod, "load_conversation_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr(prep_mod, "core_memory_withdrawal_revision", AsyncMock(return_value="0" * 64))

    @contextlib.asynccontextmanager
    async def _noop_execution_guard(**_kwargs):
        yield

    monkeypatch.setattr(direct_run_mod, "execution_guard", _noop_execution_guard)
    monkeypatch.setattr(sub_start_mod, "execution_start_guard", _noop_execution_guard)
    monkeypatch.setattr(direct_run_mod, "require_active_agent_tools", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sub_start_mod,
        "require_active_sub_agent_relationships",
        AsyncMock(return_value=None),
    )


class _UniqueViolation(Exception):
    pgcode = "23505"

    def __init__(self, constraint_name: str) -> None:
        self.constraint_name = constraint_name


# The unique index a concurrent writer's seq collides on.
_CONVERSATION_PART_SEQ_CONSTRAINT = "idx_cp_conversation_seq"


def _unique_violation_error(constraint_name: str) -> IntegrityError:
    return IntegrityError(statement="INSERT ...", params=None, orig=_UniqueViolation(constraint_name))


class _FakeAgent:
    def __init__(self) -> None:
        self.name = "TestAgent"
        self.role = ExecutionType.AGENT
        self.tool_manager = ToolManager(agent_name=self.name)
        self.config = AgentConfig(
            name=self.name,
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
            llm_config={"model": "openai/gpt-5.5"},
        )

        self._db_agent_id: str | None = None
        self.call_ids: list[str] = []
        self.run_kwargs: list[dict] = []
        self.available_tool_names: set[str] = {"send_slack_dm", "send_slack_message"}

    async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:
        return frozenset()

    def resolve_selected_tool_names(self, selected_tools: list[str] | None, *, request_context=None) -> set[str]:
        if selected_tools is None:
            return set(self.available_tool_names)
        unresolved = [tool_name for tool_name in selected_tools if tool_name not in self.available_tool_names]
        if unresolved:
            raise ValueError(f"Unknown selected_tools entries for agent '{self.name}': {', '.join(unresolved)}")
        return set(selected_tools)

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
        self.run_kwargs.append(kwargs)
        _ = (input, stream, verbose, call_id, conversation_id, message_id, conversation_history, kwargs)
        self.call_ids.append(call_id)
        if False:
            yield None
        return


def _close_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
    coro.close()
    return None


def _run_fire_and_forget(coro, *, description: str = "", on_error=None):  # noqa: ANN001, ARG001
    return asyncio.create_task(coro)


async def _collect_until_event(event_generator: Any, event_type: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    try:
        async with asyncio.timeout(5):
            async for event in event_generator:
                events.append(event)
                if event.get("type") == event_type:
                    break
    finally:
        aclose = getattr(event_generator, "aclose", None)
        if aclose is not None:
            await aclose()
    return events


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


def _assert_non_stream_response(
    response: dict[str, Any],
    *,
    conversation_id: str,
    message_id: str,
    run_status: str = "completed",
) -> None:
    assert response["events"] == []
    assert response["conversation_id"] == conversation_id
    assert response["message_id"] == message_id
    assert response["success"] is True
    assert response["run_status"] == run_status
    if run_status == "completed":
        assert response["error"] is None


def _attachment_persistence_mock(*failures: AttachmentLinkingError) -> AsyncMock:
    remaining_failures = iter(failures)

    async def _add_user_message_part(**kwargs: Any) -> ConversationPartData:
        try:
            failure = next(remaining_failures)
        except StopIteration:
            return ConversationPartData(
                id=kwargs["part_id"],
                conversation_id=kwargs["conversation_id"],
                part_type="user",
                seq=kwargs["seq"],
                content=kwargs["content"],
                enrichment_data=kwargs.get("enrichment_data"),
                extra_metadata=kwargs.get("extra_metadata", {}),
            )
        raise failure

    return AsyncMock(side_effect=_add_user_message_part)


def _fake_root_answer(
    monkeypatch,
    content: str,
    *,
    part_id: str = "part-9",
    conversation_id: str = "conv-1",
    extra_metadata: dict[str, Any] | None = None,
) -> None:
    """Persist ``content`` as the root agent's final text for whichever root call the payload reads."""

    async def get_conversation_parts(_conversation_id: str, **kwargs: Any) -> list[ConversationPartData]:
        if kwargs.get("part_type") != AGENT_TEXT_PART_TYPE:
            return []
        return [
            ConversationPartData(
                id=part_id,
                conversation_id=conversation_id,
                seq=1,
                part_type=AGENT_TEXT_PART_TYPE,
                call_id=kwargs["root_call_id"],
                content=content,
                extra_metadata={"final_response": True, **(extra_metadata or {})},
            )
        ]

    monkeypatch.setattr(shared_mod.ConversationService, "get_conversation_parts", get_conversation_parts)
    # Plain answers present no artifacts.
    monkeypatch.setattr(ArtifactService, "presented_artifact_descriptors", AsyncMock(return_value=[]))


_JSON_WORKFLOW_OUTPUT = {"workflow_output": {"version": 1, "kind": "json"}}
_PARTIAL_ANSWER = {"partial": True}


def _fake_replay_reads(
    monkeypatch,
    *,
    lookups: tuple[bool, ...] | None = None,
    replay_run: SimpleNamespace | None = None,
    in_flight_runs: tuple[Any, ...] = (),
    conversation_id: str = "conv-lock",
    assistant_text: tuple[str, str] | None = None,
) -> SimpleNamespace:
    """Fake the conversation reads behind a dedup replay and the turn-serialization guard.

    ``ConversationService`` is the boundary: a replay looks the message part up, then reads its
    conversation and run; the guard lists the conversation's in-flight runs. ``lookups`` answers the
    part lookups in order (``True`` finds the persisted message); ``None`` always misses.
    ``assistant_text`` is the ``(part_id, content)`` the replayed run answered with.
    """
    pending = iter(lookups) if lookups is not None else None

    async def get_conversation_part(_message_id: str):  # noqa: ANN202
        found = next(pending) if pending is not None else False
        return SimpleNamespace(conversation_id=conversation_id, started_at=utc_now_aware()) if found else None

    async def list_runs(_conversation_id: str, *, message_id: str | None = None, **_kwargs: Any) -> list[Any]:
        if message_id is not None:
            return [replay_run] if replay_run is not None else []
        return list(in_flight_runs)

    if assistant_text is not None:
        _fake_root_answer(monkeypatch, assistant_text[1], part_id=assistant_text[0], conversation_id=conversation_id)

    reads = SimpleNamespace(
        part_lookup=AsyncMock(side_effect=get_conversation_part),
        list_runs=AsyncMock(side_effect=list_runs),
        budget_warning=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(shared_mod.ConversationService, "get_conversation_part", reads.part_lookup)
    monkeypatch.setattr(shared_mod.ConversationService, "list_runs", reads.list_runs)
    monkeypatch.setattr(
        shared_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata=None)),
    )
    monkeypatch.setattr(chat_replay, "get_for_turn", reads.budget_warning)
    return reads


def _replay_lookups(reads: SimpleNamespace) -> list[Any]:
    """The message ids the dedup replay looked up, in order."""
    return [lookup.args[0] for lookup in reads.part_lookup.await_args_list]


def _patch_automated_in_progress_response(monkeypatch) -> SimpleNamespace:
    """Every replay finds the persisted message with its run still running."""
    return _fake_replay_reads(
        monkeypatch,
        lookups=(True,) * 10,
        replay_run=SimpleNamespace(
            id="run-1",
            status="running",
            root_call_id="rc-1",
            error_info=None,
            started_at=utc_now_aware(),
            updated_at=utc_now_aware(),
        ),
    )


@pytest.mark.asyncio
async def test_agent_text_response_payload_filters_query_to_root_agent_text(monkeypatch):
    from app import agent_start_service as exec_mod

    captured: dict[str, Any] = {}

    async def _fake_get_conversation_parts(conversation_id: str, **kwargs: Any):
        captured["conversation_id"] = conversation_id
        captured.update(kwargs)
        return [
            ConversationPartData(
                conversation_id="conv_1",
                id="seg_2",
                seq=2,
                part_type=AGENT_TEXT_PART_TYPE,
                call_id="root_1",
                content="second",
                extra_metadata={"final_response": True},
            ),
            ConversationPartData(
                conversation_id="conv_1",
                id="seg_child",
                seq=3,
                part_type=AGENT_TEXT_PART_TYPE,
                call_id="child_1",
                content="child",
                extra_metadata={},
            ),
            ConversationPartData(
                conversation_id="conv_1",
                id="seg_1",
                seq=1,
                part_type=AGENT_TEXT_PART_TYPE,
                call_id="root_1",
                content="first",
                extra_metadata={},
            ),
        ]

    monkeypatch.setattr(exec_mod.ConversationService, "get_conversation_parts", _fake_get_conversation_parts)

    payload = await exec_mod._agent_text_response_payload("conv_1", "root_1")

    assert captured["conversation_id"] == "conv_1"
    assert captured["part_type"] == AGENT_TEXT_PART_TYPE
    assert captured["root_call_id"] == "root_1"
    assert payload == {
        "assistant_message": "first\n\nsecond",
        "assistant_part_id": "seg_2",
        "_workflow_output": "first\n\nsecond",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow_output_metadata",
    [
        {"version": 1, "kind": "json"},
    ],
)
async def test_agent_text_response_payload_materializes_json_workflow_output(
    monkeypatch,
    workflow_output_metadata,
):
    from app import agent_start_service as exec_mod

    async def _fake_get_conversation_parts(*args: Any, **kwargs: Any):
        return [
            ConversationPartData(
                conversation_id="conv_1",
                id="seg_1",
                seq=1,
                part_type=AGENT_TEXT_PART_TYPE,
                call_id="root_1",
                content='{"type":"a","customer":{"category":"enterprise"}}',
                extra_metadata={
                    "final_response": True,
                    "workflow_output": workflow_output_metadata,
                },
            )
        ]

    monkeypatch.setattr(exec_mod.ConversationService, "get_conversation_parts", _fake_get_conversation_parts)

    payload = await exec_mod._agent_text_response_payload("conv_1", "root_1")

    assert payload["_workflow_output"] == {
        "type": "a",
        "customer": {"category": "enterprise"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '["a","b"]',
        '{"score":NaN}',
    ],
)
async def test_agent_text_response_payload_rejects_invalid_marked_json_output(monkeypatch, content):
    from app import agent_start_service as exec_mod

    async def _fake_get_conversation_parts(*args: Any, **kwargs: Any):
        return [
            ConversationPartData(
                conversation_id="conv_1",
                id="seg_1",
                seq=1,
                part_type=AGENT_TEXT_PART_TYPE,
                call_id="root_1",
                content=content,
                extra_metadata={
                    "final_response": True,
                    "workflow_output": {"version": 1, "kind": "json"},
                },
            )
        ]

    monkeypatch.setattr(exec_mod.ConversationService, "get_conversation_parts", _fake_get_conversation_parts)

    with pytest.raises(ValueError, match="workflow output"):
        await exec_mod._agent_text_response_payload("conv_1", "root_1")


def _build_request(
    exec_mod,
    *,
    stream: bool = False,
    attachment_ids: list[str] | None = None,
    **overrides,
):
    request_data = {
        "message": "Need earlier context",
        "conversation_id": "conv-lock",
        "message_id": "msg-lock",
        "stream": stream,
        "attachment_ids": attachment_ids,
    }
    request_data.update(overrides)
    return exec_mod.BaseAgentRequest(**request_data)


def test_build_runtime_kwargs_carries_show_reasoning_setting():
    request = _build_request(exec_mod)

    kwargs = exec_mod.build_runtime_kwargs(
        request,
        user_id="test-user",
        show_reasoning=False,
    )

    assert kwargs["show_reasoning"] is False


def _patch_common_chat_dependencies(
    monkeypatch,
    exec_mod,
    *,
    lock_acquired: bool = True,
    attachment_error: Exception | None = None,
    runtime_kwargs_error: Exception | None = None,
    fake_agent: _FakeAgent | None = None,
    ensure_conversation_result: Any | None = None,
):
    fake_agent = fake_agent or _FakeAgent()

    # This fixture owns replay/retrieval orchestration, with KB content access
    # supplied by each test. Owner projection has separate boundary coverage.
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.visible_knowledge_base_ids",
        AsyncMock(side_effect=lambda _request, _principal, ids: ids),
    )

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), fake_agent

    async def _fake_resolve_or_create_conversation(**kwargs):
        if ensure_conversation_result is not None:
            return ensure_conversation_result
        # Default — pass through the resolved conversation_id from the request
        # so downstream code (title generation, memory scheduling, SSE relay)
        # sees the same id the lock keyed on.
        resolved_id = kwargs.get("requested_conversation_id") or "conv_test"
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                id=resolved_id,
                agent_id=kwargs.get("agent_id"),
                origin_type=kwargs.get("origin_type"),
                origin_metadata=kwargs.get("origin_metadata"),
                title=None,
                metadata={},
            ),
        )

    async def _fake_fetch_user_profile():
        return None

    async def _fake_load_prompt_configs(_user_id):  # noqa: ARG001
        return {}

    async def _fake_load_db_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return []

    async def _fake_build_blocks(_agent_name, block_type="dynamic", **_kwargs):  # noqa: ARG001
        return []

    async def _fake_build_registered_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        return {}, []

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user, **_kwargs):  # noqa: ARG001
        if attachment_error is not None:
            if isinstance(attachment_error, ValueError):
                raise HTTPException(status_code=400, detail=str(attachment_error)) from attachment_error
            raise attachment_error
        return []

    async def _fake_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        return []

    async def _fake_reserve_seq_and_persist_user_message(**kwargs):
        _patch_common_chat_dependencies.last_persist_kwargs = dict(kwargs)
        return 0, None

    async def _fake_reserve_conversation_part_seq_block(_conversation_id, *_args, **_kwargs):  # noqa: ANN001
        return 0

    def _fake_build_runtime_kwargs(request, **kwargs):  # noqa: ANN001, ARG001
        if runtime_kwargs_error is not None:
            raise runtime_kwargs_error
        return {}

    try_lock_mock = AsyncMock(side_effect=grant_request_lock) if lock_acquired else AsyncMock(return_value=None)
    release_lock_mock = AsyncMock(return_value=None)
    auto_skip_mock = AsyncMock(return_value=None)

    monkeypatch.setattr("app.agent_chat_execution.init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr("app.agent_chat_execution.prime_tenant_artifact_types_best_effort", AsyncMock())
    monkeypatch.setattr(exec_mod, "require_conversation_access", AsyncMock(return_value=None))
    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    monkeypatch.setattr(exec_mod.ConversationService, "find_conversation_by_origin", AsyncMock(return_value=None))

    async def _fake_get_or_create_by_origin(**kwargs):
        resolved = await _fake_resolve_or_create_conversation(requested_conversation_id=None, **kwargs)
        return resolved.conversation, resolved.was_created

    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_or_create_conversation_by_origin",
        _fake_get_or_create_by_origin,
    )
    monkeypatch.setattr(prep_mod, "fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", _fake_load_prompt_configs)
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", _fake_load_db_prompt_blocks)
    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
    monkeypatch.setattr(prep_mod.prompt_block_registry, "build_blocks", _fake_build_blocks)
    monkeypatch.setattr(prep_mod, "gather_authorized_attachment_contents", _fake_gather_authorized_attachment_contents)
    monkeypatch.setattr(
        prep_mod.ConversationService,
        "reserve_conversation_part_seq_block",
        _fake_reserve_conversation_part_seq_block,
    )
    monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _fake_reserve_seq_and_persist_user_message)
    monkeypatch.setattr("app.agent_chat_execution.build_runtime_kwargs", _fake_build_runtime_kwargs)
    monkeypatch.setattr(prep_mod, "build_request_context", _empty_request_context)
    patch_root_turn_ownership(monkeypatch, exec_mod)

    async def _record_admitted_message_completion(**kwargs):
        _patch_common_chat_dependencies.last_persist_kwargs.update(
            user_turn_metadata=kwargs["enrichment_data"], turn_input=kwargs["turn_input"]
        )

    monkeypatch.setattr(
        exec_mod.ConversationService, "complete_admitted_user_message", _record_admitted_message_completion
    )
    # No replay finds a persisted message and no conversation has an in-flight run;
    # tests override to exercise dedup replay or the ``turn_in_flight`` rejection.
    replay_reads = _fake_replay_reads(monkeypatch)
    monkeypatch.setattr(exec_mod, "fire_and_forget", _close_fire_and_forget)
    monkeypatch.setattr(det_mod, "fire_and_forget", _close_fire_and_forget)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", _noop_schedule_memory_creation)
    monkeypatch.setattr(det_mod.agent_chat_runtime, "schedule_memory_creation", _noop_schedule_memory_creation)
    monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(prep_mod, "auto_recall_conversations", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "start_conversation_run",
        AsyncMock(return_value="run-chat-test"),
    )
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "settle_conversation_run",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "auto_skip_pending_question_requests", auto_skip_mock)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", try_lock_mock)
    record_request_lock_releases(monkeypatch, release_lock_mock)
    _patch_common_chat_dependencies.last_agent = fake_agent
    _patch_common_chat_dependencies.last_auto_skip = auto_skip_mock
    _patch_common_chat_dependencies.last_replay_reads = replay_reads
    _patch_common_chat_dependencies.last_persist_kwargs = {}

    return try_lock_mock, release_lock_mock


@pytest.mark.asyncio
@pytest.mark.parametrize("request_debug", [False, True])
async def test_chat_request_debug_is_the_only_trace_capture_gate(monkeypatch, request_debug):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    fake_agent._db_agent_id = "agent-db-id"
    ordinary_conversation = exec_mod.ConversationResolveResult(
        was_created=True,
        conversation=SimpleNamespace(
            id="conv-lock",
            agent_id="agent-db-id",
            origin_metadata=None,
            origin_type=None,
            title=None,
            metadata={},
        ),
    )
    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        fake_agent=fake_agent,
        ensure_conversation_result=ordinary_conversation,
    )
    monkeypatch.setattr("app.agent_chat_execution.bind_knowledge_base_scope_authority", AsyncMock())
    monkeypatch.setattr(
        "app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope", AsyncMock(return_value=None)
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, debug=request_debug),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert fake_agent.run_kwargs[0]["persist_trace_phases"] is request_debug


def _patch_direct_subagent_lock_dependencies(
    monkeypatch,
    exec_mod,
    *,
    lock_acquired: bool = True,
    resolve_side_effect: Exception | None = None,
):
    class _FakeSubAgent:
        name = "TestSubAgent"
        role = ExecutionType.SUB_AGENT
        _db_agent_id = "sub-agent-db-id"
        config = SimpleNamespace(
            available=True,
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
        )

        available_tool_names: set[str] = {"send_slack_dm", "send_slack_message"}

        async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:
            return frozenset()

        def resolve_selected_tool_names(self, selected_tools: list[str] | None, *, request_context=None) -> set[str]:
            if selected_tools is None:
                return set(self.available_tool_names)
            unresolved = [tool_name for tool_name in selected_tools if tool_name not in self.available_tool_names]
            if unresolved:
                raise ValueError(f"Unknown selected_tools entries for agent '{self.name}': {', '.join(unresolved)}")
            return set(selected_tools)

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), SimpleNamespace(name="ParentAgent", _active_sub_agent_fingerprints=None)

    async def _fake_require_sub_agent(_agent, _subagent_id):  # noqa: ARG001
        return _FakeSubAgent()

    async def _fake_resolve_or_create_conversation(**kwargs):
        if resolve_side_effect is not None:
            raise resolve_side_effect
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None,
                id=kwargs.get("requested_conversation_id") or "conv-server-generated",
                origin_metadata=None,
                origin_type="direct_sub_agent_chat",
                title=None,
            ),
        )

    try_lock_mock = AsyncMock(side_effect=grant_request_lock) if lock_acquired else AsyncMock(return_value=None)
    release_lock_mock = AsyncMock(return_value=None)
    resolve_mock = AsyncMock(side_effect=_fake_resolve_or_create_conversation)

    monkeypatch.setattr(sub_start_mod, "init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(sub_start_mod, "require_sub_agent", _fake_require_sub_agent)
    monkeypatch.setattr(sub_start_mod, "resolve_or_create_conversation", resolve_mock)
    _fake_replay_reads(monkeypatch)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", try_lock_mock)
    record_request_lock_releases(monkeypatch, release_lock_mock)

    return try_lock_mock, release_lock_mock, resolve_mock


@pytest.mark.asyncio
async def test_persist_user_message_links_attachments_before_return(monkeypatch):
    from app import agent_start_service as exec_mod

    add_message_mock = AsyncMock(return_value=None)
    fire_and_forget_mock = Mock(side_effect=AssertionError("attachment links must not be fire-and-forget"))
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", add_message_mock)
    monkeypatch.setattr(exec_mod, "fire_and_forget", fire_and_forget_mock)

    await chat_message_persistence._persist_user_message(
        conversation_id="conv-attach",
        message_id="msg-attach",
        content="see attached",
        seq=7,
        log_label="test",
        started_at=_SENT_AT,
        attachment_ids=[FILE_1_ID, "file-2"],
    )

    add_message_mock.assert_awaited_once()
    assert add_message_mock.await_args.kwargs["attachment_ids"] == [FILE_1_ID, "file-2"]
    fire_and_forget_mock.assert_not_called()


@pytest.mark.asyncio
async def test_persist_user_message_preserves_references_when_retry_finds_another_conflict(monkeypatch):
    from app import agent_start_service as exec_mod

    add_message_mock = _attachment_persistence_mock(
        AttachmentLinkingError(["file-reused"], already_linked_ids=["file-reused"]),
        AttachmentLinkingError(["file-fresh"], already_linked_ids=["file-fresh"]),
    )
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", add_message_mock)

    await chat_message_persistence._persist_user_message(
        conversation_id="conv-attach",
        message_id="msg-attach",
        content="compare the uploaded notes",
        seq=7,
        log_label="test",
        started_at=_SENT_AT,
        user_turn_metadata={
            "attachments": [
                {"file_id": "file-reused", "filename": "old.md", "file_type": ".md"},
                {"file_id": "file-fresh", "filename": "new.txt", "file_type": ".txt"},
            ]
        },
        attachment_ids=["file-reused", "file-fresh"],
    )

    calls = [item.kwargs for item in add_message_mock.await_args_list]
    assert "attachment_ids" not in calls[2]
    assert calls[2]["extra_metadata"][ATTACHMENT_REFERENCE_IDS_METADATA_KEY] == [
        "file-reused",
        "file-fresh",
    ]


@pytest.mark.asyncio
async def test_persist_user_message_rejects_missing_attachment_found_during_retry(monkeypatch):
    from app import agent_start_service as exec_mod

    add_message_mock = _attachment_persistence_mock(
        AttachmentLinkingError(["file-reused"], already_linked_ids=["file-reused"]),
        AttachmentLinkingError(["file-missing"]),
    )
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", add_message_mock)

    with pytest.raises(HTTPException) as exc_info:
        await chat_message_persistence._persist_user_message(
            conversation_id="conv-attach",
            message_id="msg-attach",
            content="compare the uploaded notes",
            seq=7,
            log_label="test",
            started_at=_SENT_AT,
            user_turn_metadata={
                "attachments": [
                    {"file_id": "file-reused"},
                    {"file_id": "file-missing"},
                ]
            },
            attachment_ids=["file-reused", "file-missing"],
        )

    assert exc_info.value.status_code == 400
    assert add_message_mock.await_count == 2


@pytest.mark.asyncio
async def test_persist_user_message_rejects_malformed_accumulated_reference_metadata(monkeypatch):
    from app import agent_start_service as exec_mod

    add_message_mock = _attachment_persistence_mock(
        AttachmentLinkingError(["file-reused"], already_linked_ids=["file-reused"])
    )
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", add_message_mock)

    with pytest.raises(HTTPException) as exc_info:
        await chat_message_persistence._persist_user_message(
            conversation_id="conv-attach",
            message_id="msg-attach",
            content="review the uploaded notes",
            seq=7,
            log_label="test",
            started_at=_SENT_AT,
            user_turn_metadata={"attachments": [{"file_id": "file-reused"}]},
            extra_metadata={ATTACHMENT_REFERENCE_IDS_METADATA_KEY: ["file-reused", 7]},
            attachment_ids=["file-reused"],
        )

    assert exc_info.value.status_code == 400
    add_message_mock.assert_awaited_once()


@pytest.mark.parametrize(
    ("user_turn_metadata", "attachment_ids", "failed_ids", "already_linked_ids"),
    [
        pytest.param(
            {"attachments": [{"file_id": "different-file"}]},
            ["file-reused"],
            ["file-reused"],
            ["file-reused"],
            id="reused-file-without-authorized-snapshot",
        ),
        pytest.param(
            {"attachments": [{"file_id": "file-reused"}, {"file_id": "file-missing"}]},
            ["file-reused", "file-missing"],
            ["file-reused", "file-missing"],
            ["file-reused"],
            id="reused-file-mixed-with-missing-file",
        ),
    ],
)
@pytest.mark.asyncio
async def test_persist_user_message_rejects_unverified_attachment_references(
    monkeypatch,
    user_turn_metadata,
    attachment_ids,
    failed_ids,
    already_linked_ids,
):
    from app import agent_start_service as exec_mod

    add_message_mock = AsyncMock(
        side_effect=AttachmentLinkingError(
            failed_ids,
            already_linked_ids=already_linked_ids,
        )
    )
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", add_message_mock)

    with pytest.raises(HTTPException) as exc_info:
        await chat_message_persistence._persist_user_message(
            conversation_id="conv-attach",
            message_id="msg-attach",
            content="review the uploaded notes",
            seq=7,
            log_label="test",
            started_at=_SENT_AT,
            user_turn_metadata=user_turn_metadata,
            attachment_ids=attachment_ids,
        )

    assert exc_info.value.status_code == 400
    add_message_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_persist_user_message_rejects_failed_attachment_link(monkeypatch):
    from app import agent_start_service as exec_mod

    monkeypatch.setattr(
        exec_mod.ConversationService,
        "add_user_message_part",
        AsyncMock(side_effect=AttachmentLinkingError(["missing-file"])),
    )
    monkeypatch.setattr(
        exec_mod,
        "fire_and_forget",
        Mock(side_effect=AssertionError("attachment links must not be fire-and-forget")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await chat_message_persistence._persist_user_message(
            conversation_id="conv-attach",
            message_id="msg-attach",
            content="see attached",
            seq=7,
            log_label="test",
            started_at=_SENT_AT,
            attachment_ids=["missing-file"],
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "One or more attachments could not be linked to the message."


@pytest.mark.asyncio
async def test_persist_user_message_duplicate_part_returns_already_processed_409(monkeypatch):
    from app import agent_start_service as exec_mod

    monkeypatch.setattr(
        exec_mod.ConversationService,
        "add_user_message_part",
        AsyncMock(side_effect=_unique_violation_error("conversation_parts_pkey")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await chat_message_persistence._persist_user_message(
            conversation_id="conv-dup",
            message_id="msg-dup",
            content="hello",
            seq=7,
            log_label="test",
            started_at=_SENT_AT,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.details["error_code"] == exec_mod.ERROR_CODE_ALREADY_PROCESSED
    assert "Message has already been processed" in exc_info.value.details["message"]
    assert exc_info.value.code == exec_mod.ERROR_CODE_ALREADY_PROCESSED  # sent as X-AgentFlow-Error-Code


@pytest.mark.asyncio
async def test_persist_user_message_seq_collision_uses_recovery_path(monkeypatch):
    from app import agent_start_service as exec_mod

    warning_mock = Mock()
    monkeypatch.setattr(exec_mod.logger, "warning", warning_mock)
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "add_user_message_part",
        AsyncMock(side_effect=_unique_violation_error("idx_cp_conversation_seq")),
    )

    with pytest.raises(chat_message_persistence._UserMessageSeqCollision):
        await chat_message_persistence._persist_user_message(
            conversation_id="conv-seq",
            message_id="msg-new",
            content="hello",
            seq=2,
            log_label="test",
            started_at=_SENT_AT,
        )

    warning_mock.assert_called_once()
    assert warning_mock.call_args.kwargs["exc_info"] is True


@pytest.mark.asyncio
async def test_reserve_seq_and_persist_user_message_recovers_seq_collision(monkeypatch):
    from app import agent_start_service as exec_mod

    reserved_seqs = [2, 65538]
    persisted_seqs: list[int] = []

    async def _reserve_seq(_conversation_id: str) -> int:
        return reserved_seqs.pop(0)

    async def _add_user_message_part(**kwargs):  # noqa: ANN003
        persisted_seqs.append(kwargs["seq"])
        if len(persisted_seqs) == 1:
            raise _unique_violation_error(_CONVERSATION_PART_SEQ_CONSTRAINT)

    monkeypatch.setattr(exec_mod.ConversationService, "reserve_conversation_part_seq_block", _reserve_seq)
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", _add_user_message_part)

    next_seq, started_at = await chat_message_persistence.reserve_seq_and_persist_user_message(
        conversation_id="conv-seq",
        message_id="msg-new",
        content="hello",
        log_label="test",
    )

    assert persisted_seqs == [2, 65538]
    assert next_seq == 65539
    assert started_at is None


@pytest.mark.asyncio
async def test_reserve_seq_and_persist_user_message_exhausts_seq_collision_retries(monkeypatch):
    from app import agent_start_service as exec_mod

    reserved_seqs = [2, 65538, 131074]
    persisted_seqs: list[int] = []
    safe_increment_mock = Mock()

    async def _reserve_seq(_conversation_id: str) -> int:
        return reserved_seqs.pop(0)

    async def _add_user_message_part(**kwargs):  # noqa: ANN003
        persisted_seqs.append(kwargs["seq"])
        raise _unique_violation_error(_CONVERSATION_PART_SEQ_CONSTRAINT)

    monkeypatch.setattr(exec_mod.ConversationService, "reserve_conversation_part_seq_block", _reserve_seq)
    monkeypatch.setattr(exec_mod.ConversationService, "add_user_message_part", _add_user_message_part)
    monkeypatch.setattr(chat_message_persistence, "safe_increment", safe_increment_mock)

    with pytest.raises(HTTPException) as exc_info:
        await chat_message_persistence.reserve_seq_and_persist_user_message(
            conversation_id="conv-seq",
            message_id="msg-new",
            content="hello",
            log_label="test",
        )

    assert exc_info.value.status_code == 503
    # The ApiError handler sends the code as X-AgentFlow-Error-Code; the exception carries it as ``code``.
    assert isinstance(exc_info.value, ApiError)
    assert exc_info.value.code == "conversation_seq_reservation_exhausted"
    assert "conversation_seq_reservation_exhausted" in exc_info.value.detail
    assert "Could not reserve a conversation message sequence" in exc_info.value.detail
    assert persisted_seqs == [2, 65538, 131074]
    safe_increment_mock.assert_called_once_with(
        "conversation.user_message_seq_collision.exhausted",
        tags=[
            "attempts:3",
            "error_code:conversation_seq_reservation_exhausted",
        ],
    )


@pytest.mark.asyncio
async def test_chat_duplicate_request_returns_409_without_releasing(monkeypatch):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=False)

    with pytest.raises(HTTPException, match="Duplicate request") as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.details["error_code"] == exec_mod.ERROR_CODE_DUPLICATE_IN_FLIGHT
    assert exc_info.value.code == exec_mod.ERROR_CODE_DUPLICATE_IN_FLIGHT  # sent as X-AgentFlow-Error-Code
    assert "/api/v1/conversations/{conversation_id}/stream" in exc_info.value.details["message"]
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_goal_slash_text_is_preserved_as_ordinary_chat(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)
    persisted_user_parts: list[dict[str, Any]] = []
    title_requests: list[tuple[str, str]] = []

    async def _capture_user_message(**kwargs):
        persisted_user_parts.append(kwargs)
        return 0, None

    def _capture_title_request(conversation_id: str, message: str, *, user_seq: int, budget_context):
        _ = budget_context
        title_requests.append((conversation_id, message))

        async def _noop_title():
            return None

        return _noop_title()

    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _capture_user_message)
    monkeypatch.setattr(exec_mod, "generate_title_background", _capture_title_request)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, message="/goal Ship the onboarding flow"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert persisted_user_parts[0]["content"] == "/goal Ship the onboarding flow"

    turn_input = persisted_user_parts[0]["turn_input"]["content"]
    assert "/goal Ship the onboarding flow" in turn_input
    assert title_requests == [("conv-lock", "/goal Ship the onboarding flow")]


@pytest.mark.asyncio
async def test_chat_passes_raw_user_prompt_to_guardrail_enforcement(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, message="Summarize my tasks."),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert fake_agent.run_kwargs[0]["guardrail_user_prompt"] == "Summarize my tasks."


@pytest.mark.asyncio
async def test_machine_chat_binds_tool_approval_policies_for_enabled_tools(monkeypatch):
    from app import agent_start_service as exec_mod
    from framework.context.tool_context import clear_context, get_tool_approval_policy

    class _ApprovalPolicyAgent(_FakeAgent):
        async def run(self, **kwargs):  # noqa: ANN003
            self.run_kwargs.append(kwargs)
            self.policy_checks = {
                "send_slack_dm": get_tool_approval_policy("send_slack_dm"),
                "send_slack_message": get_tool_approval_policy("send_slack_message"),
            }
            if False:
                yield None
            return

    fake_agent = _ApprovalPolicyAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    try:
        response = await agent_chat_execution.start_agent_chat(
            _build_request(
                exec_mod,
                selected_tools=["send_slack_dm", "send_slack_message"],
                tool_approval_policies={
                    "never": {"tool_names": ["send_slack_dm"]},
                    "always": {"tool_names": ["send_slack_message"]},
                },
            ),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_MACHINE,
            credentials=None,
        )
    finally:
        clear_context()

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert fake_agent.policy_checks == {
        "send_slack_dm": "never",
        "send_slack_message": "always",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected_tools", "expected_tools"),
    [(["send_slack_dm"], {"send_slack_dm"}), ([], set())],
)
async def test_chat_binds_selected_tools_before_prompt_block_preload(monkeypatch, selected_tools, expected_tools):
    from app import agent_start_service as exec_mod
    from framework.context.tool_context import clear_context, get_tools

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)
    observed_tool_sets: list[frozenset[str] | None] = []

    async def _capture_prompt_preload(_agent_name, **_kwargs):
        observed_tool_sets.append(get_tools())
        return {}, []

    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _capture_prompt_preload)

    try:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, selected_tools=selected_tools),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    finally:
        clear_context()

    assert observed_tool_sets
    assert all(tool_names == frozenset(expected_tools) for tool_names in observed_tool_sets)


@pytest.mark.asyncio
async def test_user_chat_cannot_set_tool_approval_policies(monkeypatch):
    from app import agent_start_service as exec_mod
    from framework.context.tool_context import clear_context

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    try:
        with pytest.raises(HTTPException) as exc_info:
            await agent_chat_execution.start_agent_chat(
                _build_request(
                    exec_mod,
                    selected_tools=["send_slack_dm"],
                    tool_approval_policies="never",
                ),
                delivery=det_mod.agent_turn_http_response,
                id="AnyAgent",
                current_user=TEST_USER,
                credentials=None,
            )
    finally:
        clear_context()

    assert exc_info.value.status_code == 403
    assert fake_agent.run_kwargs == []


@pytest.mark.asyncio
async def test_chat_rejects_unknown_selected_tools_before_agent_run(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(
                exec_mod,
                selected_tools=["all"],
            ),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unknown selected_tools entries for agent 'TestAgent': all"
    assert fake_agent.run_kwargs == []


@pytest.mark.asyncio
async def test_chat_rejects_unknown_selected_tools_before_kb_scope_or_artifact_prime(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)
    resolve_kb_scope = AsyncMock(return_value=None)
    prime_artifacts = AsyncMock(return_value=None)
    monkeypatch.setattr("app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope", resolve_kb_scope)
    monkeypatch.setattr("app.agent_chat_execution.prime_tenant_artifact_types_best_effort", prime_artifacts)

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(
                exec_mod,
                selected_tools=["all"],
            ),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    assert fake_agent.run_kwargs == []
    resolve_kb_scope.assert_not_awaited()
    prime_artifacts.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_preserves_implicit_kb_selection_before_runtime_maximums_are_applied(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod)
    resolve_kb_scope = AsyncMock(return_value=[])

    def _apply_runtime_resources(request, _current_user):  # noqa: ANN001
        request.knowledge_bases = ["kb-bound-but-not-agent-assigned"]
        return SimpleNamespace()

    monkeypatch.setattr(
        "app.agent_chat_execution.apply_runtime_effective_resources_to_request", _apply_runtime_resources
    )
    monkeypatch.setattr("app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope", resolve_kb_scope)
    monkeypatch.setattr(
        "app.agent_chat_execution.prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None)
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, knowledge_bases=None),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response["success"] is True
    assert resolve_kb_scope.await_args.kwargs["requested_kb_ids"] is None


def test_machine_chat_rejects_tool_approval_policies_for_unenabled_tools():
    from app import agent_start_service as exec_mod

    with pytest.raises(ValidationError, match="not enabled by 'selected_tools'"):
        _build_request(
            exec_mod,
            selected_tools=[],
            tool_approval_policies={
                "always": {"tool_names": ["send_slack_message"]},
            },
        )


def test_selected_tools_distinguishes_omitted_from_empty():
    from app import agent_start_service as exec_mod

    agent = _FakeAgent()

    assert (
        agent_tool_preflight._resolve_selected_tools_for_request(agent, _build_request(exec_mod))
        == agent.available_tool_names
    )
    assert (
        agent_tool_preflight._resolve_selected_tools_for_request(agent, _build_request(exec_mod, selected_tools=[]))
        == set()
    )


@pytest.mark.asyncio
async def test_direct_subagent_duplicate_request_returns_409_before_conversation_resolution(monkeypatch):
    from app import agent_start_service as exec_mod

    try_lock_mock, release_lock_mock, resolve_mock = _patch_direct_subagent_lock_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=False,
    )
    request = sub_start_mod.SubAgentCallRequest(
        message="Need earlier context",
        conversation_id="conv-lock",
        message_id="msg-lock",
        stream=False,
    )

    with pytest.raises(HTTPException, match="Duplicate request") as exc_info:
        await sub_start_mod.start_sub_agent(
            request,
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 409
    try_lock_mock.assert_awaited_once_with(
        tenant_id="contoso",
        conversation_id="conv-lock",
        message_id="msg-lock",
        ttl_sec=30,
    )
    resolve_mock.assert_not_awaited()
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_subagent_preserves_request_lock_unavailability(monkeypatch):
    from app import agent_start_service as exec_mod

    try_lock_mock, release_lock_mock, resolve_mock = _patch_direct_subagent_lock_dependencies(
        monkeypatch,
        exec_mod,
    )
    try_lock_mock.side_effect = RequestLockUnavailable(retry_after_seconds=30)

    with pytest.raises(RequestLockUnavailable):
        await sub_start_mod.start_sub_agent(
            sub_start_mod.SubAgentCallRequest(
                message="Need earlier context",
                conversation_id="conv-lock",
                message_id="msg-lock",
                stream=False,
            ),
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    resolve_mock.assert_not_awaited()
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_subagent_rejects_unknown_selected_tools_before_conversation_resolution(monkeypatch):
    from app import agent_start_service as exec_mod

    try_lock_mock, release_lock_mock, resolve_mock = _patch_direct_subagent_lock_dependencies(
        monkeypatch,
        exec_mod,
    )
    request = sub_start_mod.SubAgentCallRequest(
        message="Need earlier context",
        message_id="msg-lock",
        stream=False,
        selected_tools=["all"],
    )

    with pytest.raises(HTTPException) as exc_info:
        await sub_start_mod.start_sub_agent(
            request,
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unknown selected_tools entries for agent 'TestSubAgent': all"
    try_lock_mock.assert_not_awaited()
    resolve_mock.assert_not_awaited()
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_subagent_new_thread_skips_request_lock_before_server_generated_id(monkeypatch):
    from app import agent_start_service as exec_mod

    try_lock_mock, release_lock_mock, resolve_mock = _patch_direct_subagent_lock_dependencies(
        monkeypatch,
        exec_mod,
        resolve_side_effect=RuntimeError("stop after resolve"),
    )
    request = sub_start_mod.SubAgentCallRequest(
        message="Need earlier context",
        message_id="msg-lock",
        stream=False,
    )

    with pytest.raises(HTTPException) as exc_info:
        await sub_start_mod.start_sub_agent(
            request,
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 500
    try_lock_mock.assert_not_awaited()
    resolve_mock.assert_awaited_once()
    assert resolve_mock.await_args.kwargs["requested_conversation_id"] is None
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_subagent_binds_catalog_scopes_before_dynamic_blocks(monkeypatch):
    from app import agent_start_service as exec_mod
    from framework.context.tool_context import clear_context, get_artifacts, get_knowledge_bases, get_skills

    class _FakeSubAgent:
        name = "TestSubAgent"
        role = ExecutionType.SUB_AGENT
        _db_agent_id = "sub-agent-db-id"
        config = SimpleNamespace(
            available=True,
            max_turns=25,
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
        )

        def resolve_selected_tool_names(self, selected_tools, **_kwargs):  # noqa: ANN001
            return set(selected_tools or [])

        async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:  # noqa: ARG002
            return frozenset()

        def execute_as_tool(self, **_kwargs):  # noqa: ANN001
            async def _events():
                if False:
                    yield None

            return _events()

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), SimpleNamespace(name="ParentAgent", _active_sub_agent_fingerprints=None)

    async def _fake_require_sub_agent(_agent, _subagent_id):  # noqa: ARG001
        return _FakeSubAgent()

    async def _fake_resolve_or_create_conversation(**kwargs):
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None,
                id=kwargs.get("requested_conversation_id") or "conv-server-generated",
                origin_metadata=None,
                origin_type="direct_sub_agent_chat",
                title=None,
            ),
        )

    resolved_requests: list[list[str] | None] = []

    async def _fake_resolve_requested_agent_knowledge_base_scope(**kwargs):
        requested = kwargs.get("requested_kb_ids")
        resolved_requests.append(requested)
        return ["kb-assigned"] if requested is None else list(requested)

    def _apply_runtime_resources(request, _current_user):  # noqa: ANN001
        request.knowledge_bases = ["kb-bound-but-not-agent-assigned"]
        return SimpleNamespace()

    observed: dict[str, object] = {}

    async def _fake_build_registered_prompt_blocks(_agent_name, **_kwargs):  # noqa: ANN001
        observed["skills"] = get_skills()
        observed["artifacts"] = get_artifacts()
        observed["knowledge_bases"] = get_knowledge_bases()
        return {}, []

    async def _fake_collect(_event_generator, **_kwargs):  # noqa: ANN001
        return []

    clear_context()
    try:
        monkeypatch.setattr(sub_start_mod, "init_authenticated_request", _fake_init_authenticated_request)
        monkeypatch.setattr(sub_start_mod, "require_sub_agent", _fake_require_sub_agent)
        monkeypatch.setattr(sub_start_mod, "resolve_or_create_conversation", _fake_resolve_or_create_conversation)
        monkeypatch.setattr(
            sub_start_mod,
            "resolve_requested_agent_knowledge_base_scope",
            _fake_resolve_requested_agent_knowledge_base_scope,
        )
        monkeypatch.setattr(
            sub_start_mod,
            "apply_runtime_effective_resources_to_request",
            _apply_runtime_resources,
        )
        monkeypatch.setattr(sub_start_mod, "prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None))
        monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", AsyncMock(return_value=AutoRecallOutcome(())))
        monkeypatch.setattr(prep_mod, "auto_recall_conversations", AsyncMock(return_value=AutoRecallOutcome(())))
        monkeypatch.setattr(prep_mod, "fetch_user_profile", AsyncMock(return_value=None))
        monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", AsyncMock(return_value={}))
        monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", AsyncMock(return_value=[]))
        monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
        monkeypatch.setattr(prep_mod, "build_request_context", _empty_request_context)
        monkeypatch.setattr(prep_mod, "build_context_snapshot_map", Mock(return_value={}))
        monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", AsyncMock(return_value=(0, None)))
        monkeypatch.setattr(
            prep_mod.ConversationService,
            "reserve_conversation_part_seq_block",
            AsyncMock(return_value=0),
        )
        monkeypatch.setattr(
            exec_mod.agent_chat_runtime,
            "start_conversation_run",
            AsyncMock(return_value="run-subagent-test"),
        )
        monkeypatch.setattr(sub_start_mod, "prepare_prompt_guardrails", AsyncMock(return_value=object()))
        monkeypatch.setattr(exec_mod, "collect_events_to_json", _fake_collect)
        monkeypatch.setattr(
            exec_mod.agent_chat_runtime,
            "settle_conversation_run",
            AsyncMock(return_value=None),
        )
        patch_root_turn_ownership(monkeypatch, exec_mod, direct_mod=sub_start_mod)

        response = await sub_start_mod.start_sub_agent(
            sub_start_mod.SubAgentCallRequest(
                message="Need earlier context",
                message_id="msg-scope",
                stream=False,
                skills=["skill-1"],
                artifacts=["artifact-1"],
                knowledge_bases=None,
            ),
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    finally:
        clear_context()

    assert response == {"events": [], "conversation_id": "conv-server-generated", "message_id": "msg-scope"}
    assert observed == {
        "skills": ["skill-1"],
        "artifacts": ["artifact-1"],
        "knowledge_bases": ["kb-assigned"],
    }
    assert resolved_requests == [None]


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_direct_subagent_cancels_started_profile_read_when_prompt_configs_fail(monkeypatch):
    from framework.agents.agent import Agent
    from framework.agents.sub_agent import SubAgent

    parent = Agent(name="ParentAgent")
    child = SubAgent(name="TestSubAgent", retrieval_mode="tool_calls")
    child._db_agent_id = "sub-agent-db-id"
    profile_started, profile_cancelled = asyncio.Event(), asyncio.Event()

    async def init_request(**_kwargs):
        return user_settings_fixture(), parent

    async def resolve_conversation(**_kwargs):
        now = utc_now_aware()
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=ConversationData(
                id="conv-server-generated",
                origin_type="user_chat",
                agent_id=child._db_agent_id,
                owner_user_id=TEST_USER.user_id,
                created_at=now,
                updated_at=now,
            ),
        )

    async def pending_profile():
        profile_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            profile_cancelled.set()
            raise

    async def unavailable_prompt(_user_id):
        await profile_started.wait()
        raise RuntimeError("prompt configs unavailable")

    monkeypatch.setattr(sub_start_mod, "init_authenticated_request", init_request)
    monkeypatch.setattr(sub_start_mod, "require_sub_agent", AsyncMock(return_value=child))
    monkeypatch.setattr(sub_start_mod, "resolve_or_create_conversation", resolve_conversation)
    _fake_replay_reads(monkeypatch)
    monkeypatch.setattr(sub_start_mod, "prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None))
    monkeypatch.setattr(child, "bind_runtime_artifact_types", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", AsyncMock(return_value=[]))
    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(sub_start_mod, "resolve_requested_agent_knowledge_base_scope", AsyncMock(return_value=None))
    monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(prep_mod, "auto_recall_conversations", AsyncMock(return_value=AutoRecallOutcome(())))
    monkeypatch.setattr(prep_mod, "gather_authorized_attachment_contents", AsyncMock(return_value=[]))
    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", AsyncMock(return_value=(1, None)))
    monkeypatch.setattr(prep_mod, "fetch_user_profile", pending_profile)
    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", unavailable_prompt)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", AsyncMock(return_value="run-profile"))
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", AsyncMock(return_value=None))
    patch_root_turn_ownership(monkeypatch, exec_mod, direct_mod=sub_start_mod)

    with pytest.raises(HTTPException) as exc_info:
        await sub_start_mod.start_sub_agent(
            sub_start_mod.SubAgentCallRequest(message="Need earlier context", message_id="msg-scope", stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 500
    assert profile_started.is_set()
    assert profile_cancelled.is_set()


@pytest.mark.asyncio
async def test_chat_releases_lock_on_http_exception_before_handoff(monkeypatch):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        attachment_error=ValueError("attachment lookup failed"),
    )

    with pytest.raises(HTTPException, match="attachment lookup failed") as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, attachment_ids=[FILE_1_ID]),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_chat_preserves_request_lock_unavailability_and_releases_prior_lock(monkeypatch):
    from app import agent_start_service as exec_mod

    conversation = SimpleNamespace(
        id="conv-lock",
        agent_id=None,
        origin_type="user_chat",
        origin_metadata=None,
        title=None,
        metadata={},
    )
    try_lock_mock, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=conversation,
        ),
    )
    try_lock_mock.side_effect = request_lock_outcomes(True, RequestLockUnavailable())

    with pytest.raises(RequestLockUnavailable):
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    release_lock_mock.assert_awaited_once_with(
        "contoso",
        "conv-lock:agent:AnyAgent",
        "msg-lock",
        owner_token=TEST_LOCK_OWNER,
    )
    assert _patch_common_chat_dependencies.last_agent.call_ids == []


@pytest.mark.asyncio
async def test_chat_does_not_wrap_prompt_config_service_with_an_endpoint_timeout(monkeypatch):
    """The prompt-config service owns its own read timeout; chat adds no required-step 504 around it."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod)

    async def _prompt_configs_time_out(_user_id):  # noqa: ANN001
        # An endpoint ``wait_for`` wrapper would catch this and answer "Required preparation step timed out" (504).
        raise TimeoutError("prompt config read")

    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", _prompt_configs_time_out)

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    # The service's own error surfaces as an internal failure, not a required-step 504.
    assert exc_info.value.status_code == 500
    assert "Required preparation step timed out" not in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_chat_prompt_config_timeout_settles_the_admitted_turn_and_releases_lock(monkeypatch):
    from app import agent_start_service as exec_mod
    from framework.services.prompt_config_service import PromptConfigReadTimeout

    fake_agent = _FakeAgent()
    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    start_run_mock = AsyncMock(return_value="run-prompt-timeout")

    async def _prompt_config_timeout(_user_id: str) -> dict[str, dict[str, Any]]:
        raise PromptConfigReadTimeout

    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", _prompt_config_timeout)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)

    with pytest.raises(PromptConfigReadTimeout):
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert fake_agent.call_ids == []
    # Input and run are admitted before preparation; the failed preparation settles the run.
    assert _patch_common_chat_dependencies.last_persist_kwargs["message_id"] == "msg-lock"
    start_run_mock.assert_awaited_once()
    release_lock_mock.assert_awaited_once_with(
        "contoso",
        "conv-lock:agent:AnyAgent",
        "msg-lock",
        owner_token=TEST_LOCK_OWNER,
    )
    exec_mod.agent_chat_runtime.settle_conversation_run.assert_awaited_once_with(
        run_id=start_run_mock.await_args.kwargs["run_id"], status="failed", error_info=ANY
    )


@pytest.mark.asyncio
async def test_chat_reports_artifact_prime_failure_without_generated_write_for_unbound_profile(monkeypatch):
    """The fakeDB profile owns input/run storage but grants no generated writer authority."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    user_message_persisted = asyncio.Event()
    persist_error_mock = AsyncMock(return_value=None)

    async def _persist_user_message(**kwargs: Any) -> tuple[int, None]:
        _patch_common_chat_dependencies.last_persist_kwargs = dict(kwargs)
        user_message_persisted.set()
        return 0, None

    async def _fail_artifact_prime_after_user_message(_tenant_name: str) -> None:
        await asyncio.wait_for(user_message_persisted.wait(), timeout=1)
        raise TypeError("artifact cache programming error")

    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _persist_user_message)
    monkeypatch.setattr(
        "app.agent_chat_execution.prime_tenant_artifact_types_best_effort",
        _fail_artifact_prime_after_user_message,
    )
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error_mock)

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 500
    assert user_message_persisted.is_set()
    persist_error_mock.assert_not_awaited()
    exec_mod.agent_chat_runtime.settle_conversation_run.assert_any_await(
        run_id=exec_mod.agent_chat_runtime.start_conversation_run.await_args.kwargs["run_id"],
        status="failed",
        error_info=ANY,
    )


@pytest.mark.asyncio
async def test_chat_releases_lock_after_non_stream_completion(monkeypatch):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_chat_persists_user_message_with_runtime_root_call_id(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    persisted_root_call_id = _patch_common_chat_dependencies.last_persist_kwargs["root_call_id"]
    start_run_call = exec_mod.agent_chat_runtime.start_conversation_run.await_args
    assert persisted_root_call_id == start_run_call.kwargs["root_call_id"]
    assert persisted_root_call_id.startswith("agent_")


@pytest.mark.asyncio
async def test_chat_overlaps_artifact_prime_with_user_message_persistence(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    artifact_started = asyncio.Event()
    release_artifact = asyncio.Event()
    events: list[str] = []

    async def _blocked_prime_artifacts(tenant_name: str) -> None:
        assert tenant_name == "contoso"
        events.append("artifact_start")
        artifact_started.set()
        await release_artifact.wait()
        events.append("artifact_done")

    async def _persist_user_message(**_kwargs: Any) -> tuple[int, None]:
        await asyncio.wait_for(artifact_started.wait(), timeout=1)
        events.append("persist_user_message")
        assert not release_artifact.is_set()
        release_artifact.set()
        return 0, None

    monkeypatch.setattr("app.agent_chat_execution.prime_tenant_artifact_types_best_effort", _blocked_prime_artifacts)
    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _persist_user_message)

    response = await asyncio.wait_for(
        agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        ),
        timeout=2,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert events == ["artifact_start", "persist_user_message", "artifact_done"]


def _root_error_event_collect(fake_agent: _FakeAgent, *, error_type: str, error_message: str):
    """Build a collect stub that emits a root-level error event for the run."""

    async def _collect(gen, **_kwargs):
        async for _ in gen:
            pass
        call_id = fake_agent.call_ids[-1]
        return [
            {
                "type": "error",
                "call_id": call_id,
                "root_call_id": call_id,
                "content": {"error_type": error_type, "error_message": error_message},
                "seq": 0,
            }
        ]

    return _collect


@pytest.mark.asyncio
async def test_chat_non_stream_payload_reports_failed_run(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    fake_agent = _patch_common_chat_dependencies.last_agent
    finish_run_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    monkeypatch.setattr(
        exec_mod,
        "collect_events_to_json",
        _root_error_event_collect(fake_agent, error_type="ToolError", error_message="tool blew up"),
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response["success"] is True
    assert response["run_status"] == "failed"
    assert response["error"]["error_type"] == "ToolError"
    assert response["error"]["error_message"] == "tool blew up"
    assert finish_run_mock.await_args.kwargs["status"] == "failed"
    assert finish_run_mock.await_args.kwargs["error_info"]["error_type"] == "ToolError"


@pytest.mark.asyncio
async def test_chat_non_stream_payload_reports_cancelled_run(monkeypatch):
    """Explicit cancellation reports run_status=cancelled without an error payload."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    fake_agent = _patch_common_chat_dependencies.last_agent
    finish_run_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    monkeypatch.setattr(
        exec_mod,
        "collect_events_to_json",
        _root_error_event_collect(fake_agent, error_type="OperationCancelled", error_message="cancelled by user"),
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response["success"] is True
    assert response["run_status"] == "cancelled"
    assert response["error"] is None
    assert finish_run_mock.await_args.kwargs["status"] == "cancelled"
    assert finish_run_mock.await_args.kwargs["error_info"] is None


def _patch_disconnect_seams(monkeypatch, exec_mod):
    """Replace fire-and-forget with real task adoption so disconnect tests
    can deterministically await the orphaned execution task."""
    adopted: list[tuple[str, asyncio.Task[Any]]] = []

    def _adopting_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ARG001
        task = asyncio.ensure_future(coro)
        adopted.append((description, task))
        return task

    async def _noop_title(*_args, **_kwargs):
        return None

    monkeypatch.setattr(exec_mod, "fire_and_forget", _adopting_fire_and_forget)
    monkeypatch.setattr(exec_mod, "generate_title_background", _noop_title)
    return adopted


@pytest.mark.asyncio
async def test_chat_non_stream_client_disconnect_lets_run_complete(monkeypatch):
    """A client disconnect (caller HTTP timeout) cancels only the request
    handler; the shielded run completes, persists its terminal status, and
    releases the dedup lock so a retry replays the terminal payload."""
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    finish_run_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    adopted = _patch_disconnect_seams(monkeypatch, exec_mod)

    collect_started = asyncio.Event()
    release_collect = asyncio.Event()

    async def _gated_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        collect_started.set()
        await release_collect.wait()
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _gated_collect)

    request_task = asyncio.create_task(
        agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    )
    await asyncio.wait_for(collect_started.wait(), timeout=2)
    request_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    # The run is still in flight: the disconnect must not finalize it as
    # cancelled or release the lock out from under the executing task.
    finish_run_mock.assert_not_awaited()
    release_lock_mock.assert_not_awaited()

    release_collect.set()
    orphaned = [task for description, task in adopted if description.startswith("client-disconnected")]
    assert len(orphaned) == 1
    await asyncio.wait_for(orphaned[0], timeout=2)

    finish_run_mock.assert_awaited_once_with(
        run_id=exec_mod.agent_chat_runtime.start_conversation_run.await_args.kwargs["run_id"],
        status="completed",
        error_info=None,
    )
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_chat_non_stream_orphaned_failure_finalizes_run(monkeypatch):
    """If the run fails after the client disconnected, the orphaned task
    still finalizes the run as failed, persists the error message, and
    releases the dedup lock."""
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    finish_run_mock = AsyncMock(return_value=None)
    persist_error_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error_mock)
    adopted = _patch_disconnect_seams(monkeypatch, exec_mod)

    collect_started = asyncio.Event()
    release_collect = asyncio.Event()

    async def _gated_failing_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        collect_started.set()
        await release_collect.wait()
        raise RuntimeError("post-disconnect failure")

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _gated_failing_collect)

    request_task = asyncio.create_task(
        agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    )
    await asyncio.wait_for(collect_started.wait(), timeout=2)
    request_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    release_collect.set()
    orphaned = [task for description, task in adopted if description.startswith("client-disconnected")]
    assert len(orphaned) == 1
    with pytest.raises(RuntimeError, match="post-disconnect failure"):
        await asyncio.wait_for(orphaned[0], timeout=2)

    finish_run_mock.assert_awaited_once()
    assert finish_run_mock.await_args.kwargs["status"] == "failed"
    assert finish_run_mock.await_args.kwargs["error_info"]["error_type"] == "RuntimeError"
    persist_error_mock.assert_awaited_once()
    assert persist_error_mock.await_args.kwargs["content"] == "**Error**: Agent run failed."
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_existing_chat_response_payload_terminal_and_running_shapes(monkeypatch):
    """The dedup replay payload carries the run's terminal status and error
    so a retrying caller can distinguish success, failure, and in-flight."""
    from app import agent_start_service as exec_mod

    _fake_root_answer(monkeypatch, "done")
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=SimpleNamespace(conversation_id="conv-1")),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata=None)),
    )
    fresh = utc_now_aware()
    failed_run = SimpleNamespace(
        id="run-1",
        status="failed",
        root_call_id="rc-1",
        error_info={"error_type": "ToolError", "error_message": "boom"},
        started_at=fresh,
        updated_at=fresh,
    )
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[failed_run]))

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")
    assert payload == {
        "success": True,
        "events": [],
        "conversation_id": "conv-1",
        "message_id": "msg-1",
        "already_processed": True,
        "in_progress": False,
        "run_status": "failed",
        "error": {"error_type": "ToolError", "error_message": "boom"},
        "assistant_message": "done",
        "assistant_part_id": "part-9",
    }

    running_run = SimpleNamespace(
        id="run-1",
        status="running",
        root_call_id="rc-1",
        error_info=None,
        started_at=fresh,
        updated_at=fresh,
    )
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[running_run]))

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")
    assert payload["in_progress"] is True
    assert payload["run_status"] == "running"
    assert payload["error"] is None


def _replay_run(**overrides) -> SimpleNamespace:
    fresh = utc_now_aware()
    data = {
        "id": "run-1",
        "status": "running",
        "root_call_id": "rc-1",
        "error_info": None,
        "started_at": fresh,
        "updated_at": fresh,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _patch_replay_deps(monkeypatch, exec_mod) -> None:
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=SimpleNamespace(conversation_id="conv-1")),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata=None)),
    )


@pytest.mark.asyncio
async def test_existing_chat_response_payload_recovers_abandoned_run(monkeypatch):
    """A run whose owning process died must not replay ``in_progress`` forever.

    Without recovery here an automated caller polling this endpoint burns its
    entire retry budget against a run that will never advance, because the only
    other stale-run sweep lives in the conversation stream that nobody reads.
    """
    from app import agent_start_service as exec_mod

    _patch_replay_deps(monkeypatch, exec_mod)
    abandoned = _replay_run(updated_at=utc_now_aware() - timedelta(hours=1))
    recovered = _replay_run(
        status="failed",
        error_info={"error_type": "StaleConversationRun", "recovered": True},
    )
    reap_orphaned_run = AsyncMock(return_value=recovered)
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[abandoned]))
    monkeypatch.setattr(exec_mod.ConversationService, "reap_orphaned_run", reap_orphaned_run)

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")

    reap_orphaned_run.assert_awaited_once_with(abandoned)
    assert payload["in_progress"] is False
    assert payload["run_status"] == "failed"
    assert payload["error"]["error_type"] == "StaleConversationRun"


@pytest.mark.asyncio
async def test_existing_chat_response_payload_leaves_heartbeating_run_in_flight(monkeypatch):
    """A long run that is still stamping liveness must keep replaying in-flight.

    Duration is not evidence of death; only a missed heartbeat window is.
    """
    from app import agent_start_service as exec_mod

    _patch_replay_deps(monkeypatch, exec_mod)
    long_but_alive = _replay_run(
        started_at=utc_now_aware() - timedelta(hours=3),
        updated_at=utc_now_aware() - timedelta(seconds=30),
    )
    reap_orphaned_run = AsyncMock()
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[long_but_alive]))
    monkeypatch.setattr(exec_mod.ConversationService, "reap_orphaned_run", reap_orphaned_run)

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")

    reap_orphaned_run.assert_not_awaited()
    assert payload["in_progress"] is True
    assert payload["run_status"] == "running"


@pytest.mark.asyncio
async def test_existing_chat_response_payload_yields_to_concurrent_terminal_outcome(monkeypatch):
    """A run that finishes between the read and the compare-and-set keeps its own outcome.

    The CAS returns ``None`` when it matched nothing, so recovery must re-read
    rather than report the stale snapshot it was holding.
    """
    from app import agent_start_service as exec_mod

    _patch_replay_deps(monkeypatch, exec_mod)
    observed = _replay_run(updated_at=utc_now_aware() - timedelta(hours=1))
    settled = _replay_run(status="completed")
    list_runs = AsyncMock(side_effect=[[observed], [settled]])
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", list_runs)
    monkeypatch.setattr(exec_mod.ConversationService, "reap_orphaned_run", AsyncMock(return_value=None))

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")

    assert list_runs.await_count == 2
    assert payload["in_progress"] is False
    assert payload["run_status"] == "completed"


@pytest.mark.asyncio
async def test_existing_chat_response_payload_replays_workflow_updated_context(monkeypatch):
    from app import agent_start_service as exec_mod

    _fake_root_answer(monkeypatch, '{"type":"a"}', extra_metadata=_JSON_WORKFLOW_OUTPUT)
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=SimpleNamespace(conversation_id="conv-1")),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata={"node_key": "n_3_agentflow_chat"})),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "list_runs",
        AsyncMock(return_value=[SimpleNamespace(status="completed", root_call_id="rc-1", error_info=None)]),
    )

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")

    assert payload["updatedContext"] == {"steps": {"n_3_agentflow_chat": {"output": {"type": "a"}}}}
    assert "_workflow_output" not in payload


@pytest.mark.asyncio
async def test_chat_response_payload_keeps_action_handles_next_to_output(monkeypatch):
    from app import agent_start_service as exec_mod

    _fake_root_answer(monkeypatch, '{"type":"a"}', extra_metadata=_JSON_WORKFLOW_OUTPUT)

    payload = await exec_mod._chat_response_payload(
        events=[
            {
                "type": "tool_result",
                "content": {
                    "action_handle": {
                        "kind": "email_message",
                        "message_id": "message-1",
                    }
                },
            }
        ],
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="rc-1",
        run_status="completed",
        error_info=None,
        origin_metadata={"node_key": "n_3_agentflow_chat"},
    )

    step_output = payload["updatedContext"]["steps"]["n_3_agentflow_chat"]
    assert step_output["output"] == {"type": "a"}
    assert step_output["action"] == {
        "kind": "email_message",
        "origin": "agent",
        "message_id": "message-1",
    }
    assert "assistant_message" not in step_output


@pytest.mark.asyncio
@pytest.mark.parametrize("run_status", ["failed", "cancelled", "running"])
async def test_chat_response_payload_only_publishes_workflow_output_after_success(monkeypatch, run_status):
    from app import agent_start_service as exec_mod

    _fake_root_answer(monkeypatch, "partial")

    payload = await exec_mod._chat_response_payload(
        events=[],
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="rc-1",
        run_status=run_status,
        error_info={"error_type": "Failure"} if run_status == "failed" else None,
        origin_metadata={"node_key": "n_3_agentflow_chat"},
    )

    assert "updatedContext" not in payload


@pytest.mark.asyncio
async def test_chat_response_payload_surfaces_max_turns_truncation_flags(monkeypatch):
    from app import agent_start_service as exec_mod

    error_info = {
        "error_type": "MaxTurnsExceeded",
        "error_message": "Agent run reached its maximum turn budget before completing the requested work.",
        "stop_reason": "max_turns",
        "truncated": True,
    }
    _fake_root_answer(monkeypatch, "partial", extra_metadata=_PARTIAL_ANSWER)

    payload = await exec_mod._chat_response_payload(
        events=[],
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="root-1",
        run_status="failed",
        error_info=error_info,
    )

    assert payload["run_status"] == "failed"
    assert payload["error"] == error_info
    assert payload["stop_reason"] == "max_turns"
    assert payload["truncated"] is True
    assert payload["assistant_message"] == "partial"


@pytest.mark.asyncio
async def test_existing_chat_response_payload_replays_max_turns_truncation_flags(monkeypatch):
    from app import agent_start_service as exec_mod

    error_info = {
        "error_type": "MaxTurnsExceeded",
        "error_message": "Agent run reached its maximum turn budget before completing the requested work.",
        "stop_reason": "max_turns",
        "truncated": True,
    }
    _fake_root_answer(monkeypatch, "partial", extra_metadata=_PARTIAL_ANSWER)
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=SimpleNamespace(conversation_id="conv-1")),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata=None)),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "list_runs",
        AsyncMock(return_value=[SimpleNamespace(status="failed", root_call_id="root-1", error_info=error_info)]),
    )

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")

    assert payload["run_status"] == "failed"
    assert payload["error"] == error_info
    assert payload["stop_reason"] == "max_turns"
    assert payload["truncated"] is True
    assert payload["assistant_message"] == "partial"


@pytest.mark.asyncio
async def test_existing_chat_response_payload_no_run_row_within_grace_reports_running(monkeypatch):
    """A just-persisted user message whose run row has not appeared yet (the
    message is persisted before the run row) replays as running within the
    grace window so a fast retry waits instead of resubmitting."""
    from datetime import datetime, timedelta, timezone

    from app import agent_start_service as exec_mod

    recent_part = SimpleNamespace(
        conversation_id="conv-1",
        started_at=datetime.now(timezone.utc) - timedelta(seconds=5),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=recent_part),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata={"node_key": "n_1_agentflow_chat"})),
    )
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[]))

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")
    assert payload["run_status"] == "running"
    assert payload["in_progress"] is True
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_existing_chat_response_payload_stale_partless_message_reports_unknown(monkeypatch):
    """A user message older than the grace window with no run row means the
    turn crashed between message persistence and run creation; report a
    non-running status so the client can recover/resubmit instead of replaying
    in_progress=true forever."""
    from datetime import datetime, timedelta, timezone

    from app import agent_start_service as exec_mod

    stale_part = SimpleNamespace(
        conversation_id="conv-1",
        started_at=datetime.now(timezone.utc) - timedelta(seconds=chat_replay.NO_RUN_ROW_RUNNING_GRACE_SEC + 30),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=stale_part),
    )
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_metadata={"node_key": "n_1_agentflow_chat"})),
    )
    monkeypatch.setattr(exec_mod.ConversationService, "list_runs", AsyncMock(return_value=[]))

    payload = await agent_chat_execution.existing_chat_response_payload("conv-1", "msg-1")
    assert payload["run_status"] == "unknown"
    assert payload["in_progress"] is False
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_chat_auto_skips_pending_question_for_fresh_prompt(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv-lock",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    _patch_common_chat_dependencies.last_auto_skip.assert_awaited_once_with(
        conversation_id="conv-lock",
        user_id=canonical_test_user_id("test-user"),
    )


@pytest.mark.asyncio
async def test_chat_new_conversation_skips_dedup_replay_queries(monkeypatch):
    """A freshly-created conversation cannot already hold this turn's part, so
    the TTFT-critical first turn skips the two guaranteed-miss dedup queries
    (surfaced here as the replay's message-part lookup)."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None, id="conv-lock", origin_type="user_chat", origin_metadata=None, title=None, metadata={}
            ),
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    _patch_common_chat_dependencies.last_replay_reads.part_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_existing_conversation_runs_dedup_replay_query(monkeypatch):
    """An existing conversation (was_created=False) still runs the upfront
    dedup check so a same-turn retry replays instead of re-running."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv-lock",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert _replay_lookups(_patch_common_chat_dependencies.last_replay_reads) == ["msg-lock"]


@pytest.mark.asyncio
async def test_chat_root_switch_skips_replay_for_previous_agent_turn(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv-lock",
                agent_id="OtherAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    # The previous agent's turn persisted this message id; the switched turn must not replay it.
    replay_reads = _fake_replay_reads(monkeypatch, lookups=(True,) * 3, replay_run=_replay_run(status="completed"))
    switch_mock = AsyncMock(
        return_value=SimpleNamespace(
            id="conv-lock",
            agent_id="AnyAgent",
            origin_type="user_chat",
            origin_metadata=None,
            title=None,
            metadata={},
        )
    )
    monkeypatch.setattr(exec_mod.ConversationService, "update_conversation", switch_mock)
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))
    invalidate_agent_cache = Mock()
    monkeypatch.setattr(agent_chat_execution.prompt_block_registry, "invalidate_agent_cache", invalidate_agent_cache)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    replay_reads.part_lookup.assert_not_awaited()
    switch_mock.assert_awaited_once_with("conv-lock", agent_id="AnyAgent")
    invalidate_agent_cache.assert_called_once_with(tenant_id="contoso", agent_name="TestAgent")


@pytest.mark.asyncio
async def test_chat_duplicate_insert_replays_existing_response(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv-lock",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    # The upfront replay misses; the replay after the losing insert finds the completed turn.
    replay_reads = _fake_replay_reads(monkeypatch, lookups=(False, True), replay_run=_replay_run(status="completed"))
    monkeypatch.setattr(
        prep_mod,
        "reserve_seq_and_persist_user_message",
        AsyncMock(
            side_effect=exec_mod.conflict_error(
                error_code=exec_mod.ERROR_CODE_ALREADY_PROCESSED,
                message=(
                    "Message has already been processed. Reconnect to "
                    "/api/v1/conversations/conv-lock/stream or fetch conversation history."
                ),
            )
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response["already_processed"] is True
    assert (response["conversation_id"], response["message_id"]) == ("conv-lock", "msg-lock")
    assert response["run_status"] == "completed"
    assert _replay_lookups(replay_reads) == ["msg-lock", "msg-lock"]
    # The replay is scoped to the authenticated user.
    replay_reads.budget_warning.assert_awaited_once_with("conv-lock", canonical_test_user_id("test-user"), "rc-1")
    # Admission detects the duplicate before the turn prepares.
    _patch_common_chat_dependencies.last_auto_skip.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_stream_duplicate_acceptance_returns_recovery_without_repreparing_attachments(monkeypatch):
    from app import agent_start_service as exec_mod

    # A duplicate-insert retry targets an existing conversation, so resolution
    # reports was_created=False and the upfront dedup check runs.
    _, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv-lock",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    # The upfront replay misses; the recovery replay finds the accepted turn still running.
    replay_reads = _fake_replay_reads(
        monkeypatch, lookups=(False, True), replay_run=_replay_run(status="running"), conversation_id="conv-lock"
    )
    accept_turn_mock = AsyncMock(
        side_effect=exec_mod.conflict_error(
            error_code=exec_mod.ERROR_CODE_ALREADY_PROCESSED,
            message=(
                "Message has already been processed. Reconnect to "
                "/api/v1/conversations/conv-lock/stream or fetch conversation history."
            ),
        )
    )
    gather_attachments_mock = AsyncMock(
        return_value=[
            {
                "metadata": {"file_id": FILE_1_ID, "original_name": "notes.md", "file_type": ".md"},
                "content": {"text": "notes"},
            }
        ]
    )
    start_run_mock = AsyncMock(return_value="run-duplicate-recovery")
    captured: dict[str, Any] = {}

    def _fake_create_sse_response(event_generator, **kwargs):  # noqa: ANN001
        captured["event_generator"] = event_generator
        captured["kwargs"] = kwargs
        return {"stream": True}

    monkeypatch.setattr(exec_mod, "accept_chat_turn", accept_turn_mock)
    monkeypatch.setattr(prep_mod, "gather_authorized_attachment_contents", gather_attachments_mock)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", _fake_create_sse_response)
    monkeypatch.setattr(det_mod, "fire_and_forget", _run_fire_and_forget)
    # The collision belongs to atomic acceptance, before another run or
    # attachment preparation. Recovery remains scoped to the authenticated user.
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True, attachment_ids=[FILE_1_ID]),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    assert _replay_lookups(replay_reads) == ["msg-lock"]
    assert captured["kwargs"]["cancel_on_disconnect"] is False
    events = await _collect_until_event(captured["event_generator"], "stream_recovery")
    assert _replay_lookups(replay_reads) == ["msg-lock", "msg-lock"]
    # Recovery remains scoped to the authenticated user.
    replay_reads.budget_warning.assert_awaited_once_with("conv-lock", canonical_test_user_id("test-user"), "rc-1")
    # Existing conversation → the turn-serialization guard also acquires and
    # releases its conversation-scoped lease, so the per-turn request lock
    # release is one of two awaited releases.
    release_lock_mock.assert_any_await("contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER)
    accept_turn_mock.assert_awaited_once()
    assert accept_turn_mock.await_args.kwargs["message_id"] == "msg-lock"
    gather_attachments_mock.assert_not_awaited()
    start_run_mock.assert_not_awaited()
    assert events[-1:] == [
        {
            "type": "stream_recovery",
            "content": {
                "terminal": True,
                "conversation_id": "conv-lock",
                "message_id": "msg-lock",
                "recovery_stream": "/api/v1/conversations/conv-lock/stream",
                "already_processed": True,
                "in_progress": True,
                "run_status": "running",
                "message": (
                    "Message has already been accepted. Use the conversation stream to recover the current state."
                ),
                "error": None,
            },
        }
    ]


@pytest.mark.asyncio
async def test_chat_stream_duplicate_insert_race_returns_recovery_event(monkeypatch):
    from app import agent_start_service as exec_mod

    # The losing side of an origin-dedup race resolves onto the existing
    # conversation (was_created=False), so the upfront dedup check runs.
    try_lock_mock, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv_test",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    duplicate_error = exec_mod.conflict_error(
        error_code=exec_mod.ERROR_CODE_ALREADY_PROCESSED,
        message=(
            "Message has already been processed. Reconnect to "
            "/api/v1/conversations/conv_test/stream or fetch conversation history."
        ),
    )
    # The upfront replay misses; the recovery replay finds the accepted turn still running.
    replay_reads = _fake_replay_reads(
        monkeypatch, lookups=(False, True), replay_run=_replay_run(status="running"), conversation_id="conv_test"
    )
    accept_turn_mock = AsyncMock(side_effect=duplicate_error)
    start_run_mock = AsyncMock(return_value="run-duplicate-race")
    captured: dict[str, Any] = {}

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user, **_kwargs):  # noqa: ARG001
        return [
            {
                "metadata": {
                    "file_id": FILE_1_ID,
                    "original_name": "artifactfs_implementation_plan.md",
                    "file_type": ".md",
                },
                "content": {"text": "implementation notes"},
            }
        ]

    def _fake_create_sse_response(event_generator, **kwargs):  # noqa: ANN001
        captured["event_generator"] = event_generator
        captured["kwargs"] = kwargs
        return {"stream": True}

    monkeypatch.setattr(exec_mod, "accept_chat_turn", accept_turn_mock)
    monkeypatch.setattr(prep_mod, "gather_authorized_attachment_contents", _fake_gather_authorized_attachment_contents)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", _fake_create_sse_response)
    monkeypatch.setattr(det_mod, "fire_and_forget", _run_fire_and_forget)
    # Atomic acceptance detects the losing insert before preparation starts.
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(
            exec_mod,
            stream=True,
            conversation_id=None,
            origin_type="user_chat",
            origin_id="client-created-conversation",
            attachment_ids=[FILE_1_ID],
        ),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    # First message (conversation_id=None) now locks on the per-user new-thread
    # namespace keyed on the client message_id, so a retried first submit can't
    # double-bill — while a different user reusing the same message_id won't collide.
    new_thread_key = f"{exec_mod._NEW_THREAD_LOCK_NAMESPACE}:{TEST_USER.user_id}:agent:AnyAgent"
    # The first-message lock keys on the per-user new-thread namespace. Resolution
    # reports was_created=False (the losing side of an origin-dedup race), so the
    # turn-serialization guard also acquires its conversation-scoped lock — two
    # acquires total.
    try_lock_mock.assert_any_await(
        tenant_id="contoso",
        conversation_id=new_thread_key,
        message_id="msg-lock",
        ttl_sec=agent_chat_execution.DEFAULT_SSE_CONNECTION_TIMEOUT,
    )
    assert _replay_lookups(replay_reads) == ["msg-lock"]
    assert captured["kwargs"]["cancel_on_disconnect"] is False
    events = await _collect_until_event(captured["event_generator"], "stream_recovery")
    assert _replay_lookups(replay_reads) == ["msg-lock", "msg-lock"]
    # Recovery remains scoped to the authenticated user.
    replay_reads.budget_warning.assert_awaited_once_with("conv_test", canonical_test_user_id("test-user"), "rc-1")
    # The first-message lock (per-user new-thread namespace) is released once the
    # duplicate-recovery stream takes over, freeing the retry slot. The turn guard
    # releases its own conversation-scoped lease too, so this is one of two.
    release_lock_mock.assert_any_await(
        "contoso",
        new_thread_key,
        "msg-lock",
        owner_token=TEST_LOCK_OWNER,
    )
    accept_turn_mock.assert_awaited_once()
    assert accept_turn_mock.await_args.kwargs["message_id"] == "msg-lock"
    start_run_mock.assert_not_awaited()
    assert events[-1:] == [
        {
            "type": "stream_recovery",
            "content": {
                "terminal": True,
                "conversation_id": "conv_test",
                "message_id": "msg-lock",
                "recovery_stream": "/api/v1/conversations/conv_test/stream",
                "already_processed": True,
                "in_progress": True,
                "run_status": "running",
                "message": (
                    "Message has already been accepted. Use the conversation stream to recover the current state."
                ),
                "error": None,
            },
        }
    ]


@pytest.mark.asyncio
async def test_chat_keeps_sub_agent_prompt_block_work_off_the_response_path(monkeypatch):
    """Sub-agent prompt blocks are warmed in the background, never inline.

    Originally this asserted the chat path touched sub-agents at all (#451,
    "reduce hidden agent latency"). Warming them is what stops the first
    delegated call building its blocks inline mid-turn, so the guard that still
    matters is *where* the work happens: scheduled through ``fire_and_forget``,
    so nothing about the response waits on it. Closing the scheduled coroutine
    here proves it — the sub-agents are never touched while the response is
    produced.

    Snapshots stay root-only: a snapshot published for a build that failed
    would read as "the endpoint tried, do not retry" and leave the sub-agent
    with no blocks at all.
    """
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    fake_agent.config.retrieval_mode = "tool_calls"
    fake_agent._db_agent_id = "root-agent-db-id"
    child_agent = SimpleNamespace(
        name="ChildAgent",
        role=ExecutionType.SUB_AGENT,
        config=SimpleNamespace(available=True),
        _db_agent_id="child-agent-db-id",
    )
    fake_agent.list_sub_agent_ids = Mock(return_value=["child-agent"])  # type: ignore[attr-defined]
    fake_agent.get_sub_agent = AsyncMock(return_value=child_agent)  # type: ignore[attr-defined]
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)
    load_db_prompt_blocks = AsyncMock(return_value=[])
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", load_db_prompt_blocks)

    scheduled: list[str] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        coro.close()
        return None

    monkeypatch.setattr(prep_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert "sub_agent_prompt_block_warm" in scheduled
    fake_agent.list_sub_agent_ids.assert_not_called()
    fake_agent.get_sub_agent.assert_not_awaited()
    load_db_prompt_blocks.assert_awaited_once_with(None, include_unavailable=True, include_all_dynamic_overrides=False)
    context_snapshots = fake_agent.run_kwargs[0]["request_context"].context_snapshots
    assert "root-agent-db-id" in context_snapshots
    assert "ChildAgent" not in context_snapshots
    assert "child-agent-db-id" not in context_snapshots


@pytest.mark.asyncio
async def test_day_at_a_glance_chat_skips_title_and_memory_side_effects(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_automated_in_progress_response(monkeypatch)
    scheduled: list[str] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        coro.close()
        return None

    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod, "fire_and_forget", _capture_fire_and_forget)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, origin_type="system_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(
        response,
        conversation_id="conv-lock",
        message_id="msg-lock",
        run_status="running",
    )
    assert scheduled == ["in-progress non-stream chat execution conv-lock"]
    schedule_memory_mock.assert_not_called()


@pytest.mark.asyncio
async def test_workflow_chat_origin_titles_but_skips_memory_by_default(monkeypatch):
    """Workflow-node chats (origin_type=workflow_chat) are user-visible: the
    delegated user can open and continue them, so they must get a title to be
    findable in the sidebar. The autonomous kickoff turn still must not seed
    the user's sleep-time memory — with no explicit ``automated`` flag the
    origin-based fallback suppresses the memory write."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_automated_in_progress_response(monkeypatch)
    scheduled: list[str] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        coro.close()
        return None

    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod, "fire_and_forget", _capture_fire_and_forget)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, origin_type="workflow_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(
        response,
        conversation_id="conv-lock",
        message_id="msg-lock",
        run_status="running",
    )
    assert scheduled == [
        "generate conversation title",
        "in-progress non-stream chat execution conv-lock",
    ]
    schedule_memory_mock.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("eval_environment", [None, "generic"])
async def test_internal_eval_chat_skips_title_generation_and_memory_side_effects(monkeypatch, eval_environment):
    """Eval conversations keep explicit labels and never seed ordinary user memory."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_automated_in_progress_response(monkeypatch)
    scheduled: list[str] = []
    create_conversation = AsyncMock(side_effect=exec_mod.resolve_or_create_conversation)
    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", create_conversation)
    experiment_id = str(uuid4())

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        coro.close()
        return None

    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod, "fire_and_forget", _capture_fire_and_forget)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    response = await agent_chat_execution.execute_agent_chat(
        delivery=det_mod.agent_turn_http_response,
        request=_build_request(exec_mod, stream=False),
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
        evaluation=EvalChatContext(experiment_id=experiment_id, environment=eval_environment),
    )

    _assert_non_stream_response(
        response,
        conversation_id="conv-lock",
        message_id="msg-lock",
        run_status="running",
    )
    exec_mod.agent_chat_runtime.start_conversation_run.assert_awaited_once()
    assert scheduled == ["in-progress non-stream chat execution conv-lock"]
    schedule_memory_mock.assert_not_called()
    create_conversation.assert_awaited_once()
    created = create_conversation.await_args.kwargs
    assert created["origin_type"] == "experiment"
    assert created["origin_id"] == experiment_id
    expected_origin_metadata = {"surface": "internal_eval"}
    if eval_environment is not None:
        expected_origin_metadata["eval_environment"] = eval_environment
    assert created["origin_metadata"] == expected_origin_metadata


@pytest.mark.asyncio
async def test_internal_eval_chat_rejects_existing_user_conversation(monkeypatch):
    """An eval continuation cannot append to an ordinary user conversation."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv-lock",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )

    with pytest.raises(HTTPException, match="experiment-owned conversation"):
        await agent_chat_execution.execute_agent_chat(
            delivery=det_mod.agent_turn_http_response,
            request=_build_request(exec_mod, stream=False),
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
            evaluation=EvalChatContext(experiment_id=str(uuid4())),
        )


@pytest.mark.asyncio
async def test_workflow_chat_non_stream_titles_at_kickoff_not_completion(monkeypatch):
    """Live workflow-chat contract: the title task is scheduled when the
    kickoff turn starts, not when the blocking non-stream run finishes — the
    SPA lists the conversation while the journey node is still executing."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_automated_in_progress_response(monkeypatch)
    scheduled: list[str] = []
    adopted: list[asyncio.Task[Any]] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        if description.startswith("in-progress non-stream"):
            task = asyncio.create_task(coro)
            adopted.append(task)
            return task
        coro.close()
        return None

    monkeypatch.setattr(exec_mod, "fire_and_forget", _capture_fire_and_forget)

    collect_started = asyncio.Event()
    release_collect = asyncio.Event()

    async def _gated_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        collect_started.set()
        await release_collect.wait()
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _gated_collect)

    request_task = asyncio.create_task(
        agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=False, origin_type="workflow_chat", automated=True),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    )
    await asyncio.wait_for(collect_started.wait(), timeout=2)
    response = await asyncio.wait_for(request_task, timeout=2)
    _assert_non_stream_response(
        response,
        conversation_id="conv-lock",
        message_id="msg-lock",
        run_status="running",
    )
    # The conversation is available while the run is still in flight.
    assert "generate conversation title" in scheduled

    release_collect.set()
    await asyncio.wait_for(asyncio.gather(*adopted), timeout=2)


@pytest.mark.asyncio
async def test_workflow_chat_automated_false_schedules_sleep_time_when_memory_disabled(monkeypatch):
    """A human follow-up still schedules independent Wiki curation when memory is off."""
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True, fake_agent=fake_agent)

    async def _memory_disabled_request(**_kwargs):
        return user_settings_fixture({"capabilities": {"memoryEnabled": False}}), fake_agent

    monkeypatch.setattr("app.agent_chat_execution.init_authenticated_request", _memory_disabled_request)
    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, origin_type="workflow_chat", automated=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    schedule_memory_mock.assert_called_once_with(
        "conv-lock",
        canonical_test_user_id("test-user"),
        "contoso",
        agent_id=None,
    )


@pytest.mark.asyncio
async def test_user_chat_automated_true_suppresses_memory(monkeypatch):
    """An explicit automated=True override suppresses the memory write even on
    a user-visible origin — the api sends this on autonomous kickoffs."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_automated_in_progress_response(monkeypatch)
    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, origin_type="user_chat", automated=True),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(
        response,
        conversation_id="conv-lock",
        message_id="msg-lock",
        run_status="running",
    )
    schedule_memory_mock.assert_not_called()


@pytest.mark.asyncio
async def test_chat_schedules_title_for_existing_placeholder_conversation(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv_untitled",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                metadata={},
                title="New Conversation",
            ),
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))
    scheduled: list[str] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        coro.close()
        return None

    monkeypatch.setattr(exec_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, conversation_id="conv_untitled", message_id="msg_untitled"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv_untitled", message_id="msg_untitled")
    assert scheduled == ["generate conversation title"]


@pytest.mark.asyncio
async def test_chat_does_not_regenerate_existing_custom_title(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv_titled",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                metadata={},
                title="QBR Prep",
            ),
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))
    scheduled: list[str] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        coro.close()
        return None

    monkeypatch.setattr(exec_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, conversation_id="conv_titled", message_id="msg_titled"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv_titled", message_id="msg_titled")
    assert scheduled == []


@pytest.mark.asyncio
async def test_existing_conversation_origin_controls_day_at_a_glance_side_effects(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                id="conv_test",
                agent_id="AnyAgent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
                metadata={},
            ),
        ),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))
    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, origin_type="system_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv_test", message_id="msg-lock")
    schedule_memory_mock.assert_called_once_with(
        "conv_test",
        canonical_test_user_id("test-user"),
        "contoso",
        agent_id=None,
    )


@pytest.mark.asyncio
async def test_day_at_a_glance_stream_hands_off_without_title_or_memory(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", Mock(return_value={"stream": True}))

    consume_detached_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod, "consume_detached_chat_stream", consume_detached_mock)
    monkeypatch.setattr("app.agent_chat_execution.consume_detached_chat_stream", consume_detached_mock)

    scheduled: list[tuple[str, Any]] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        if description == "detached chat execution conv-lock":
            scheduled.append((description, coro))
        else:
            coro.close()
        return None

    monkeypatch.setattr(det_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True, origin_type="system_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    assert [description for description, _ in scheduled] == ["detached chat execution conv-lock"]

    await scheduled[0][1]

    consume_detached_mock.assert_awaited_once()
    assert consume_detached_mock.await_args.kwargs["schedule_memory"] is False


@pytest.mark.asyncio
async def test_chat_stream_reports_run_start_failure_without_generated_error_write(monkeypatch):
    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    start_run_mock = AsyncMock(side_effect=RuntimeError("conversation run tracking could not start"))
    persist_error = AsyncMock()
    captured = {}
    scheduled = []

    def create_sse(event_generator, **kwargs):
        captured["events"] = event_generator
        captured["kwargs"] = kwargs
        return {"stream": True}

    def schedule(coro, *, description, on_error=None):
        scheduled.append((description, coro))

    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", create_sse)
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error)
    monkeypatch.setattr(det_mod, "fire_and_forget", schedule)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True, origin_type="system_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    assert captured["kwargs"]["cancel_on_disconnect"] is False
    assert [description for description, _ in scheduled] == ["detached chat execution conv-lock"]
    await scheduled[0][1]
    events = await _collect_until_event(captured["events"], "error")
    assert events[0]["type"] == "stream_accepted"
    assert events[-1]["content"]["error_type"] == "RuntimeError"
    assert events[-1]["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert events[-1]["content"]["error_category"] == "internal_error"
    start_run_mock.assert_awaited_once()
    # The stream was accepted, but run admission failed before any root writer existed.
    persist_error.assert_not_awaited()
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_preflight_failure_bounds_persistence_then_settlement_and_releases_delivery(monkeypatch):
    """Real cleanup coordinator/relay/lock with mocked storage and owner introspection, not PG writer proof."""
    run_id, root_call_id = "run-preflight", "root-preflight"
    phases = []
    loop = asyncio.get_running_loop()
    clock = {"now": loop.time()}
    budget = det_mod.PREFLIGHT_FAILURE_FINALIZATION_TIMEOUT_SECONDS

    async def blocked_persistence(*_args, **_kwargs):
        phases.append("persist")
        clock["now"] += budget
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            phases.append("persist_cancelled")
            raise

    async def blocked_settlement(**_kwargs):
        assert phases == ["persist", "persist_cancelled"]
        phases.append("settle")
        clock["now"] += budget
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            phases.append("settle_cancelled")
            raise

    persist_error = AsyncMock(side_effect=blocked_persistence)
    settle = AsyncMock(side_effect=blocked_settlement)
    release = AsyncMock()
    finish_watchdog = AsyncMock()
    monkeypatch.setattr(
        det_mod, "current_root_turn", lambda: SimpleNamespace(run_id=run_id, preserved_for_recovery=False)
    )
    monkeypatch.setattr(
        shared_mod.ConversationService, "reserve_conversation_part_seq_block", AsyncMock(return_value=7)
    )
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error)
    monkeypatch.setattr(det_mod.agent_chat_runtime, "settle_conversation_run", settle)
    record_request_lock_releases(monkeypatch, release)
    monkeypatch.setattr(det_mod, "finish_detached_run_watchdog", finish_watchdog)
    relay = det_mod._DetachedSseRelay()
    lock = RequestLockLease("contoso", "conv-lock:agent:AnyAgent", "msg-lock", "preflight-owner")

    with monkeypatch.context() as deadline_clock:
        deadline_clock.setattr(loop, "time", lambda: clock["now"])
        await det_mod._fail_preflight_detached_stream(
            relay=relay,
            conversation_id="conv-lock",
            root_call_id=root_call_id,
            lock_lease=lock,
            conversation_run_id=run_id,
            user_message_persisted=True,
            exc=RuntimeError("preparation failed"),
        )

    assert phases == ["persist", "persist_cancelled", "settle", "settle_cancelled"]
    persist_error.assert_awaited_once()
    persisted = persist_error.await_args.kwargs
    assert (persisted["conversation_id"], persisted["call_id"]) == ("conv-lock", root_call_id)
    assert persisted["extra_metadata"]["error_type"] == "RuntimeError"
    settle.assert_awaited_once()
    assert settle.await_args.kwargs["run_id"] == run_id
    assert settle.await_args.kwargs["status"] == "failed"
    assert settle.await_args.kwargs["error_info"]["error_type"] == "RuntimeError"
    assert lock.released is True
    release.assert_awaited_once_with("contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token="preflight-owner")
    finish_watchdog.assert_awaited_once_with(root_call_id)
    events = [event async for event in relay.stream()]
    assert [event["type"] for event in events] == ["error"]
    assert events[0]["content"]["error_type"] == "RuntimeError"
    assert events[0]["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert events[0]["content"]["error_category"] == "internal_error"


@pytest.mark.asyncio
async def test_chat_stream_prompt_config_timeout_settles_unbound_turn_without_generated_text(monkeypatch):
    """SSE errors and settlement remain required; the fakeDB turn has no generated-write owner."""
    from app import agent_start_service as exec_mod
    from framework.services.prompt_config_service import PromptConfigReadTimeout

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    monkeypatch.setattr("app.runtime_call_ids.is_call_active", AsyncMock(return_value=False))
    captured: dict[str, Any] = {}
    scheduled: list[Any] = []
    persist_error_mock = AsyncMock(return_value=None)
    start_run_mock = AsyncMock(return_value="run-prompt-timeout")

    async def _prompt_config_timeout(_user_id: str) -> dict[str, dict[str, Any]]:
        raise PromptConfigReadTimeout

    def _fake_create_sse_response(event_generator, **kwargs):  # noqa: ANN001
        captured["event_generator"] = event_generator
        return {"stream": True}

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(coro)
        return None

    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", _prompt_config_timeout)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", _fake_create_sse_response)
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error_mock)
    monkeypatch.setattr(det_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    detached_task = asyncio.create_task(scheduled[0])
    events: list[dict[str, Any]] = []
    async with asyncio.timeout(1):
        async for event in captured["event_generator"]:
            events.append(event)

    assert events[-1]["type"] == "error"
    assert events[-1]["content"] == {
        "error_type": "PromptConfigReadTimeout",
        "error_message": "Prompt configuration is temporarily unavailable. Retry shortly.",
        "error_source": "agentflow",
        "error_category": "required_context",
        "retryable": True,
        "retry_after_seconds": 1,
        "request_id": events[-1]["root_call_id"],
    }
    # The input was admitted and its run started before preparation failed.
    start_run_mock.assert_awaited_once()
    assert _patch_common_chat_dependencies.last_persist_kwargs["message_id"] == "msg-lock"
    await asyncio.wait_for(detached_task, timeout=1)
    exec_mod.agent_chat_runtime.settle_conversation_run.assert_any_await(
        run_id=start_run_mock.await_args.kwargs["run_id"], status="failed", error_info=ANY
    )
    persist_error_mock.assert_not_awaited()
    release_lock_mock.assert_awaited_once_with(
        "contoso",
        "conv-lock:agent:AnyAgent",
        "msg-lock",
        owner_token=TEST_LOCK_OWNER,
    )


@pytest.mark.asyncio
async def test_chat_stream_emits_run_started_event_with_run_id_after_accepted(monkeypatch):
    """The accepted event has no run id (run row created later); the follow-up does.

    Clients correlate the stream to ``/cancel/run/{run_id}`` via the
    ``stream_run_started`` event published once ``start_conversation_run``
    returns in the detached background path.
    """
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    start_run_mock = AsyncMock(return_value="run-correlated")
    captured: dict[str, Any] = {}

    def _fake_create_sse_response(event_generator, **kwargs):  # noqa: ANN001
        captured["event_generator"] = event_generator
        captured["kwargs"] = kwargs
        return {"stream": True}

    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", _fake_create_sse_response)
    scheduled: list[tuple[str, Any]] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append((description, coro))
        return None

    monkeypatch.setattr(det_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True, origin_type="system_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    await scheduled[0][1]
    events = await _collect_until_event(captured["event_generator"], "stream_run_started")

    accepted = events[0]
    assert accepted["type"] == "stream_accepted"
    # The accepted event cannot carry the run id — the row does not exist yet.
    assert "conversation_run_id" not in accepted["content"]

    run_started = events[-1]
    assert run_started["type"] == "stream_run_started"
    assert run_started["content"]["conversation_run_id"] == start_run_mock.await_args.kwargs["run_id"]
    assert run_started["call_id"] == run_started["root_call_id"]
    start_run_mock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_chat_stream_emits_preparation_progress_after_run_started(monkeypatch, automatic):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_common_chat_dependencies.last_agent.config.retrieval_mode = "both" if automatic else "tool_calls"
    _patch_common_chat_dependencies.last_agent.available_tool_names.add("retrieval")
    _patch_common_chat_dependencies.last_agent.config.kb_retrieval_options = KBRetrievalOptions(
        limit=3, neighboring_chunks_count=2, query_count=4, search_type="keyword"
    )
    monkeypatch.setattr(
        "app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope", AsyncMock(return_value=["allowed-kb"])
    )
    search = AsyncMock(return_value={"results": [], "total_results": 0})
    _patch_kb_search(monkeypatch, search)
    captured: dict[str, Any] = {}

    def _fake_create_sse_response(event_generator, **kwargs):  # noqa: ANN001
        captured["event_generator"] = event_generator
        captured["kwargs"] = kwargs
        return {"stream": True}

    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", _fake_create_sse_response)
    scheduled: list[tuple[str, Any]] = []

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append((description, coro))
        return None

    monkeypatch.setattr(det_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True, origin_type="system_chat"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    await scheduled[0][1]
    async with asyncio.timeout(5):
        events = [event async for event in captured["event_generator"]]

    [runtime_kwargs] = _patch_common_chat_dependencies.last_agent.run_kwargs
    run_context = runtime_kwargs["request_context"]
    # Root recall uses its assigned catalog; omitted run selection must let
    # delegated agents retain their own KB assignments.
    assert run_context.knowledge_bases is None
    assert run_context.for_child_agent().knowledge_bases is None

    accepted_index = next(index for index, event in enumerate(events) if event["type"] == "stream_accepted")
    run_started_index = next(index for index, event in enumerate(events) if event["type"] == "stream_run_started")
    assert accepted_index < run_started_index
    progress_events = [
        event
        for event in events[run_started_index + 1 :]
        if event["type"] == "delta" and event["content"].get("type") == "tool_progress"
    ]

    if automatic:
        search.assert_awaited_once()
        params = search.await_args.kwargs["params"]
        assert params.top_k == 3
        assert params.neighboring_chunks_count == 2
        assert params.search_type.value == "keyword"
        assert params.query_variant_count == 3
    else:
        search.assert_not_awaited()
    assert any(event["content"]["phase"] == "prep_kb_search" for event in progress_events) is automatic
    assert any(event["content"]["status"] == "Searching knowledge bases..." for event in progress_events) is automatic
    assert all(event["metadata"]["live_output"] is True for event in progress_events)
    assert all(event["metadata"]["show_in_timeline"] is False for event in progress_events)


@pytest.mark.asyncio
async def test_chat_stream_preflight_failure_cancels_setup_tasks_when_fire_and_forget_returns_none(monkeypatch):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    kb_started = asyncio.Event()
    kb_cancelled = asyncio.Event()
    artifact_started = asyncio.Event()
    artifact_cancelled = asyncio.Event()
    scheduled: list[tuple[str, Any]] = []

    async def _pending_kb_scope(**_kwargs: Any) -> list[str]:
        kb_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            kb_cancelled.set()
            raise

    async def _pending_prime_artifacts(tenant_name: str) -> None:
        assert tenant_name == "contoso"
        artifact_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            artifact_cancelled.set()
            raise

    async def _resolve_conversation(**kwargs: Any):
        await asyncio.wait_for(kb_started.wait(), timeout=1)
        await asyncio.wait_for(artifact_started.wait(), timeout=1)
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None,
                id=kwargs.get("requested_conversation_id") or "conv_test",
                origin_metadata=None,
                origin_type=kwargs.get("origin_type"),
                title=None,
                metadata={},
            ),
        )

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append((description, coro))
        return None

    monkeypatch.setattr("app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope", _pending_kb_scope)
    monkeypatch.setattr("app.agent_chat_execution.prime_tenant_artifact_types_best_effort", _pending_prime_artifacts)
    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _resolve_conversation)
    monkeypatch.setattr(
        "app.agent_chat_execution.ensure_runtime_call_id_available", AsyncMock(side_effect=RuntimeError("busy"))
    )
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(det_mod, "create_sse_response", Mock(return_value={"stream": True}))
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", AsyncMock(return_value=None))
    monkeypatch.setattr(det_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"stream": True}
    assert [description for description, _ in scheduled] == ["detached chat execution conv-lock"]

    await scheduled[0][1]

    assert kb_cancelled.is_set()
    assert artifact_cancelled.is_set()
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_chat_stream_shutdown_cancellation_releases_preflight_resources(monkeypatch):
    from app import agent_start_service as exec_mod

    finish_run_mock = AsyncMock(return_value=None)
    sse_lease = Mock()
    guardrail_started = asyncio.Event()
    scheduled: list[Any] = []
    try_lock_mock, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
    )
    try_lock_mock.side_effect = request_lock_outcomes(True, True)

    async def _blocked_guardrail_preparation(**_kwargs: Any) -> GuardrailExecutionPlan:
        guardrail_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def _capture_fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(coro)
        return None

    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    monkeypatch.setattr("app.agent_chat_execution.prepare_prompt_guardrails", _blocked_guardrail_preparation)
    monkeypatch.setattr(
        "app.agent_chat_execution.prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))
    monkeypatch.setattr(det_mod, "fire_and_forget", _capture_fire_and_forget)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(
            exec_mod,
            stream=True,
            conversation_id=None,
            origin_type="user_chat",
            origin_id="origin-1",
        ),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert len(scheduled) == 1
    detached_task = asyncio.create_task(scheduled[0])
    guardrail_wait = asyncio.create_task(guardrail_started.wait())
    done, _ = await asyncio.wait(
        {detached_task, guardrail_wait},
        timeout=1,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if detached_task in done or detached_task.done():
        await detached_task
    assert guardrail_started.is_set()
    guardrail_wait.cancel()
    root_call_id = exec_mod.agent_chat_runtime.start_conversation_run.await_args.kwargs["root_call_id"]

    detached_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await detached_task

    async def _drain_response() -> None:
        async for _ in response.body_iterator:
            pass

    await asyncio.wait_for(_drain_response(), timeout=1)

    finish_run_mock.assert_awaited_once_with(
        run_id=exec_mod.agent_chat_runtime.start_conversation_run.await_args.kwargs["run_id"],
        status="cancelled",
        error_info=None,
    )
    assert (
        call(
            "contoso",
            "conv_test",
            exec_mod.CONVERSATION_TURN_LOCK_MESSAGE,
            owner_token=TEST_LOCK_OWNER,
        )
        in release_lock_mock.await_args_list
    )
    assert (
        call(
            "contoso",
            f"{exec_mod._NEW_THREAD_LOCK_NAMESPACE}:{TEST_USER.user_id}:agent:AnyAgent",
            "msg-lock",
            owner_token=TEST_LOCK_OWNER,
        )
        in release_lock_mock.await_args_list
    )
    assert root_call_id not in det_mod._idle_watchdogs.by_root
    sse_lease.release.assert_called_once()


@pytest.mark.asyncio
async def test_chat_ignores_client_call_id_for_runtime_cancellation_id(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False, call_id="client-supplied"),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    fake_agent = _patch_common_chat_dependencies.last_agent
    assert fake_agent.call_ids
    assert fake_agent.call_ids[0] != "client-supplied"
    assert fake_agent.call_ids[0].startswith("agent_")


def test_base_agent_request_rejects_unbounded_retrieval_options():
    from app import agent_start_service as exec_mod

    with pytest.raises(ValidationError):
        _build_request(exec_mod, retrieval_options={"limit": 5000})


@pytest.mark.asyncio
async def test_chat_conversation_run_metadata_uses_conversation_agent_scope(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    fake_agent.config.retrieval_mode = "tool_calls"
    fake_agent._db_agent_id = "agent-db-id"
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod),
        delivery=det_mod.agent_turn_http_response,
        id="RouteAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    start_run = exec_mod.agent_chat_runtime.start_conversation_run
    start_run.assert_awaited_once()
    assert start_run.await_args.kwargs["agent_id"] == "agent-db-id"


@pytest.mark.asyncio
async def test_chat_kb_search_applies_retrieval_options_to_assigned_kbs(monkeypatch):
    from app import agent_start_service as exec_mod

    class _CapturingAgent(_FakeAgent):
        def __init__(self) -> None:
            super().__init__()
            self._db_agent_id = "agent-db-id"
            self.inputs: list[str] = []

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
            self.inputs.append(input)
            async for event in super().run(
                input=input,
                stream=stream,
                verbose=verbose,
                call_id=call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=conversation_history,
                **kwargs,
            ):
                yield event

    class _FakeDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            assert agent_id == "agent-db-id"
            return ["allowed-kb"]

    fake_agent = _CapturingAgent()
    fake_agent.config.retrieval_mode = "both"
    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True, fake_agent=fake_agent)

    async def _fake_get_database():
        return _FakeDb()

    search_calls: list[dict] = []

    async def _fake_search_knowledge_bases_by_ids(*, kb_ids, params, limit):
        search_calls.append({"kb_ids": kb_ids, "params": params, "limit": limit})
        return {
            "results": [
                {
                    "kb_id": "allowed-kb",
                    "kb_name": "Allowed KB",
                    "chunk": {
                        "id": "chunk-1",
                        "source_file": "allowed.txt",
                        "chunk_index": 0,
                        "content": "Allowed KB context",
                        "metadata": {"file_name": "allowed.txt"},
                    },
                }
            ],
            "total_results": 1,
        }

    monkeypatch.setattr("app.endpoints.knowledge_base_scope.get_database", _fake_get_database)
    _patch_kb_search(monkeypatch, _fake_search_knowledge_bases_by_ids)
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.resolve_agent_knowledge_base_scope",
        AsyncMock(side_effect=lambda **kwargs: kwargs["requested_kb_ids"]),
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(
            exec_mod,
            knowledge_bases=["allowed-kb"],
            retrieval_options={
                "search_type": "keyword",
                "limit": 3,
                "metadata_filters": {"category": "support"},
                "neighboring_chunks_count": 2,
                "alpha": 0.2,
            },
        ),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert len(search_calls) == 1
    assert fake_agent.run_kwargs[0]["request_context"].for_child_agent().knowledge_bases == ["allowed-kb"]
    search_call = search_calls[0]
    assert search_call["kb_ids"] == ["allowed-kb"]
    assert search_call["limit"] == 3

    params = search_call["params"]
    assert params.query == "Need earlier context"
    assert params.top_k == 3
    assert params.search_type.value == "keyword"
    assert params.metadata_filters == {"category": "support"}
    assert params.enable_surrounding_chunks is True
    assert params.neighboring_chunks_count == 2
    assert params.alpha == pytest.approx(0.2)
    assert fake_agent.inputs and '<retrieved_knowledge name="Allowed KB"' in fake_agent.inputs[0]


@pytest.mark.asyncio
async def test_chat_surfaces_explicit_context_ref_resolution_failure(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    persisted_user_parts: list[dict[str, Any]] = []

    async def _capture_user_message(**kwargs):
        persisted_user_parts.append(kwargs)
        return 0, None

    async def _failing_resolve_entities(_context_refs, *, db):  # noqa: ARG001
        raise RuntimeError("crm resolver unavailable")

    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _capture_user_message)
    monkeypatch.setattr(prep_mod, "resolve_entities", _failing_resolve_entities)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(
            exec_mod,
            context_refs=[{"ref_system": "crm", "ref_type": "account", "ref_id": "acct-1"}],
        ),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert len(persisted_user_parts) == 1
    # Preparation enriches the admitted message with the turn's context warnings.
    turn_metadata = _patch_common_chat_dependencies.last_persist_kwargs["user_turn_metadata"]
    assert turn_metadata == {
        "automated": False,
        "regenerated": False,
        "context_warnings": [
            {
                "source": "context_refs",
                "code": "resolution_failed",
                "message": "Selected context references could not be loaded for this turn.",
                "requested_count": 1,
            }
        ],
    }
    turn_input = persisted_user_parts[0]["turn_input"]["content"]
    assert "<system_reminders>" not in turn_input
    assert "<context_loading_warnings>" not in turn_input
    assert "context_refs (resolution_failed)" not in turn_input
    request_context = fake_agent.run_kwargs[0]["request_context"]
    assert any("context_refs (resolution_failed)" in block for block in request_context.user_prompt_reminder_blocks)


@pytest.mark.asyncio
async def test_chat_kb_search_rejects_mixed_assigned_and_denied_kbs(monkeypatch):
    from app import agent_start_service as exec_mod

    class _FakeDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            assert agent_id == "agent-db-id"
            return ["allowed-kb"]

    fake_agent = _FakeAgent()
    fake_agent._db_agent_id = "agent-db-id"
    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    async def _fake_get_database():
        return _FakeDb()

    search_knowledge_bases = AsyncMock(return_value={"results": [], "total_results": 0})
    monkeypatch.setattr("app.endpoints.knowledge_base_scope.get_database", _fake_get_database)
    monkeypatch.setattr("app.endpoints.knowledge_base_scope.AgentAssignmentStore", lambda database: database)
    _patch_kb_search(monkeypatch, search_knowledge_bases)
    with pytest.raises(ApiError) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, knowledge_bases=["allowed-kb", "denied-kb"]),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.message == (
        "One or more requested knowledge bases are not assigned to this agent. Denied knowledge base IDs: denied-kb"
    )
    search_knowledge_bases.assert_not_awaited()
    assert fake_agent.run_kwargs == []
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_chat_query_rewrite_does_not_read_history_before_conversation_access(monkeypatch):
    from app import agent_start_service as exec_mod

    class _FakeDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            assert agent_id == "agent-db-id"
            return ["allowed-kb"]

    fake_agent = _FakeAgent()
    fake_agent._db_agent_id = "agent-db-id"
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    async def _fake_get_database():
        return _FakeDb()

    access_error = HTTPException(status_code=404, detail="Conversation not found")
    observed_steps: list[str] = []

    async def _deny_conversation_access(*_args, **_kwargs):
        observed_steps.append("conversation_access")
        raise access_error

    async def _recent_history(_conversation_id: str | None):
        observed_steps.append("rewrite_history")
        return []

    async def _search_knowledge_bases(**_kwargs):
        observed_steps.append("kb_search")
        return {"results": [], "total_results": 0}

    monkeypatch.setattr("app.endpoints.knowledge_base_scope.get_database", _fake_get_database)
    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _deny_conversation_access)
    monkeypatch.setattr(exec_mod.ConversationService, "recent_history_for_rewrite", _recent_history)
    _patch_kb_search(monkeypatch, _search_knowledge_bases)
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.resolve_agent_knowledge_base_scope",
        AsyncMock(side_effect=lambda **kwargs: kwargs["requested_kb_ids"]),
    )

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, knowledge_bases=["allowed-kb"], enable_query_rewrite=True),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 404
    assert observed_steps == ["conversation_access"]


@pytest.mark.asyncio
async def test_chat_overlaps_kb_scope_with_conversation_resolution(monkeypatch):
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    fake_agent._db_agent_id = "agent-db-id"
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    kb_scope_started = asyncio.Event()
    release_kb_scope = asyncio.Event()
    observed_steps: list[str] = []

    async def _blocked_resolve_kb_scope(**_kwargs: Any) -> list[str]:
        observed_steps.append("kb_scope_start")
        kb_scope_started.set()
        await asyncio.wait_for(release_kb_scope.wait(), timeout=1)
        observed_steps.append("kb_scope_done")
        return []

    async def _resolve_conversation(**kwargs: Any):
        await asyncio.wait_for(kb_scope_started.wait(), timeout=1)
        observed_steps.append("resolve_conversation")
        assert not release_kb_scope.is_set()
        release_kb_scope.set()
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None,
                id=kwargs.get("requested_conversation_id") or "conv_test",
                origin_metadata=None,
                origin_type=kwargs.get("origin_type"),
                title=None,
                metadata={},
            ),
        )

    monkeypatch.setattr(
        "app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope", _blocked_resolve_kb_scope
    )
    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _resolve_conversation)

    response = await asyncio.wait_for(
        agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, knowledge_bases=[]),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        ),
        timeout=2,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert observed_steps == ["kb_scope_start", "resolve_conversation", "kb_scope_done"]
    assert fake_agent.run_kwargs[0]["request_context"].for_child_agent().knowledge_bases == []


@pytest.mark.asyncio
async def test_chat_query_rewrite_kb_search_starts_when_authorized_history_is_ready(monkeypatch):
    from app import agent_start_service as exec_mod

    class _FakeDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            assert agent_id == "agent-db-id"
            return ["allowed-kb"]

    fake_agent = _FakeAgent()
    fake_agent.config.retrieval_mode = "both"
    fake_agent._db_agent_id = "agent-db-id"
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    async def _fake_get_database():
        return _FakeDb()

    search_started = asyncio.Event()
    order: list[str] = []

    async def _fake_build_registered_prompt_blocks(_agent_name, **_kwargs):  # noqa: ARG001
        order.append("blocks_started")
        await asyncio.wait_for(search_started.wait(), timeout=1)
        order.append("blocks_finished")
        return {}, []

    async def _search_knowledge_bases(**kwargs):
        params = kwargs["params"]
        assert params.enable_query_rewrite is True
        assert params.conversation_history == []
        order.append("kb_search")
        search_started.set()
        return {"results": [], "total_results": 0}

    monkeypatch.setattr("app.endpoints.knowledge_base_scope.get_database", _fake_get_database)
    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks)
    _patch_kb_search(monkeypatch, _search_knowledge_bases)
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.resolve_agent_knowledge_base_scope",
        AsyncMock(side_effect=lambda **kwargs: kwargs["requested_kb_ids"]),
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, knowledge_bases=["allowed-kb"], enable_query_rewrite=True),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert order.index("kb_search") < order.index("blocks_finished")


@pytest.mark.asyncio
async def test_chat_kb_search_stays_outside_agent_loop_when_retrieval_tool_enabled(monkeypatch):
    from app import agent_start_service as exec_mod

    class _CapturingAgent(_FakeAgent):
        def __init__(self) -> None:
            super().__init__()
            self._db_agent_id = "agent-db-id"

    class _FakeDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            assert agent_id == "agent-db-id"
            return ["allowed-kb"]

    build_runtime_kwargs = exec_mod.build_runtime_kwargs
    fake_agent = _CapturingAgent()
    fake_agent.config.retrieval_mode = "both"
    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True, fake_agent=fake_agent)

    async def _fake_get_database():
        return _FakeDb()

    search_knowledge_bases = AsyncMock(return_value={"results": [], "total_results": 0})
    monkeypatch.setattr("app.endpoints.knowledge_base_scope.get_database", _fake_get_database)
    monkeypatch.setattr("app.endpoints.knowledge_base_scope.AgentAssignmentStore", lambda database: database)
    _patch_kb_search(monkeypatch, search_knowledge_bases)
    monkeypatch.setattr("app.agent_chat_execution.build_runtime_kwargs", build_runtime_kwargs)
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.resolve_agent_knowledge_base_scope",
        AsyncMock(side_effect=lambda **kwargs: kwargs["requested_kb_ids"]),
    )

    response = await agent_chat_execution.start_agent_chat(
        _build_request(
            exec_mod,
            knowledge_bases=["allowed-kb"],
            retrieval_options={
                "search_type": "keyword",
                "limit": 3,
                "metadata_filters": {"category": "support"},
                "neighboring_chunks_count": 2,
                "alpha": 0.2,
            },
        ),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    search_knowledge_bases.assert_awaited_once()
    assert "retrieval_options" not in fake_agent.run_kwargs[0]

    search_kwargs = search_knowledge_bases.await_args.kwargs
    assert search_kwargs["kb_ids"] == ["allowed-kb"]
    assert search_kwargs["limit"] == 3
    params = search_kwargs["params"]
    assert params.search_type.value == "keyword"
    assert params.metadata_filters == {"category": "support"}
    assert params.enable_surrounding_chunks is True
    assert params.neighboring_chunks_count == 2
    assert params.alpha == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_chat_streaming_hands_dedup_lock_to_detached_consumer(monkeypatch):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)

    async def _fake_try_acquire_sse_slot(**_kwargs):
        return Mock()

    sse_response = object()
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", _fake_try_acquire_sse_slot)
    monkeypatch.setattr(det_mod, "create_sse_response", lambda _event_generator, **_kwargs: sse_response)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=True),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response is sse_response
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_streaming_rejects_capacity_before_persisting_user_message(monkeypatch):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    acquire_sse_mock = AsyncMock(return_value=None)
    persist_user_message_mock = AsyncMock(return_value=(0, None))
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", acquire_sse_mock)
    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", persist_user_message_mock)

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, stream=True),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 503
    acquire_sse_mock.assert_awaited_once()
    persist_user_message_mock.assert_not_awaited()
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_detached_relay_detaches_without_blocking_when_queue_fills():

    relay = agent_chat_execution._DetachedSseRelay(
        max_queue_size=1,
        root_call_id="agent-root",
        conversation_id="conv-lock",
    )

    await relay.publish({"seq": 1})
    await asyncio.wait_for(relay.publish({"seq": 2}), timeout=0.1)
    await relay.finish()

    events = []
    async for event in relay.stream():
        events.append(event)

    assert events == [
        {
            "type": "stream_detached",
            "call_id": "agent-root",
            "root_call_id": "agent-root",
            "content": {
                "terminal": True,
                "reason": "subscriber_overrun",
                "conversation_id": "conv-lock",
                "recovery_stream": "/api/v1/conversations/conv-lock/stream",
                "message": "Live event delivery detached because the subscriber fell behind.",
            },
            "timestamp": events[0]["timestamp"],
        }
    ]


@pytest.mark.asyncio
async def test_detached_relay_streams_when_watchdog_attach_fails(monkeypatch):

    attach_mock = AsyncMock(side_effect=RuntimeError("watchdog attach failed"))
    detach_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(det_mod, "detached_run_subscriber_attached", attach_mock)
    monkeypatch.setattr(det_mod, "detached_run_subscriber_detached", detach_mock)

    relay = agent_chat_execution._DetachedSseRelay(conversation_id="conv-lock", root_call_id="agent-root")
    await relay.publish({"type": "delta", "seq": 1})
    await relay.finish()

    events = [event async for event in relay.stream()]

    assert events == [{"type": "delta", "seq": 1}]
    attach_mock.assert_awaited_once_with("agent-root")
    # Attach raised, so no token was captured — detach must not run, otherwise
    # it would decrement a subscriber count this stream never incremented.
    detach_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_detached_relay_closes_when_watchdog_detach_fails(monkeypatch):

    attach_mock = AsyncMock(return_value="subscriber-token")
    detach_mock = AsyncMock(side_effect=RuntimeError("watchdog detach failed"))
    monkeypatch.setattr(det_mod, "detached_run_subscriber_attached", attach_mock)
    monkeypatch.setattr(det_mod, "detached_run_subscriber_detached", detach_mock)

    relay = agent_chat_execution._DetachedSseRelay(conversation_id="conv-lock", root_call_id="agent-root")
    await relay.publish({"type": "delta", "seq": 1})
    await relay.finish()

    events = [event async for event in relay.stream()]

    assert events == [{"type": "delta", "seq": 1}]
    assert relay._closed is True
    attach_mock.assert_awaited_once_with("agent-root")
    detach_mock.assert_awaited_once_with("agent-root", "subscriber-token")


@pytest.mark.asyncio
async def test_detached_consumer_releases_dedup_lock_after_background_completion(monkeypatch):
    from app import agent_start_service as exec_mod

    async def _event_generator():
        yield {"type": "start", "seq": 0}
        yield {"type": "end", "seq": 1}

    finish_run_mock = AsyncMock(return_value=None)
    release_lock_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    record_request_lock_releases(monkeypatch, release_lock_mock)
    schedule_memory_mock = Mock()
    monkeypatch.setattr(det_mod.agent_chat_runtime, "schedule_memory_creation", schedule_memory_mock)

    relay = agent_chat_execution._DetachedSseRelay(conversation_id="conv-lock", root_call_id="agent-root")
    await exec_mod.consume_detached_chat_stream(
        event_generator=_event_generator(),
        relay=relay,
        conversation_id="conv-lock",
        user_id="test-user",
        tenant_name="contoso",
        agent_id="agent-1",
        root_call_id="agent-root",
        lock_lease=RequestLockLease(
            tenant_id="contoso",
            conversation_id="conv-lock",
            message_id="msg-lock",
            owner_token="owner-token",
        ),
        conversation_run_id="run-1",
    )

    finish_run_mock.assert_awaited_once_with(
        run_id="run-1",
        status="completed",
        error_info=None,
    )
    release_lock_mock.assert_awaited_once_with("contoso", "conv-lock", "msg-lock", owner_token="owner-token")
    schedule_memory_mock.assert_called_once_with("conv-lock", "test-user", "contoso", agent_id="agent-1")


@pytest.mark.asyncio
async def test_prepared_automated_run_returns_conversation_before_first_agent_event(monkeypatch):
    from app import agent_start_service as exec_mod

    release_first_event = asyncio.Event()
    background_tasks: list[asyncio.Task[Any]] = []

    @contextlib.asynccontextmanager
    async def _noop_freshness(_run_id):
        yield

    async def _event_generator():
        await release_first_event.wait()
        yield Event.end(call_id="agent-root", result="done", seq=0)

    def _run_background(coro, *, description, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    # Settling the run row is the finalization the detached tail owns.
    finalize_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "conversation_run_freshness", _noop_freshness)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finalize_mock)
    monkeypatch.setattr(exec_mod, "fire_and_forget", _run_background)

    in_progress_response = {
        "success": True,
        "conversation_id": "conv-started",
        "message_id": "msg-started",
        "in_progress": True,
        "run_status": "running",
    }
    response_builder = AsyncMock(return_value=in_progress_response)
    lifecycle = exec_mod._ExecutionLifecycle(
        tenant_name="contoso",
        run_id="run-started",
        runtime_call_id="agent-root",
    )
    response = await asyncio.wait_for(
        exec_mod.execute_prepared_run(
            delivery=det_mod.agent_turn_http_response,
            lifecycle=lifecycle,
            event_generator=_event_generator(),
            conversation_id="conv-started",
            message_id="msg-started",
            user_id="test-user",
            tenant_name="contoso",
            agent_id="agent-1",
            stream=False,
            surface="chat",
            schedule_memory=False,
            persist_error_on_failure=True,
            build_non_stream_response=AsyncMock(return_value={"run_status": "completed"}),
            build_in_progress_response=response_builder,
            detached_description="detached chat execution conv-started",
        ),
        timeout=0.1,
    )

    assert response == in_progress_response
    assert lifecycle.handed_off is True
    finalize_mock.assert_not_awaited()
    response_builder.assert_awaited_once_with()

    release_first_event.set()
    await asyncio.gather(*background_tasks)
    finalize_mock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_delivery_fails", [False, True])
async def test_prepared_experiment_run_adopts_detached_execution_on_request_timeout(
    monkeypatch,
    cancel_delivery_fails,
):
    from app import agent_start_service as exec_mod

    execution_started = asyncio.Event()
    release_execution = asyncio.Event()
    background_tasks: list[asyncio.Task[Any]] = []
    cancel_callback = AsyncMock(
        side_effect=RuntimeError("cancel delivery failed") if cancel_delivery_fails else None,
    )

    async def _event_generator():
        execution_started.set()
        await release_execution.wait()
        yield Event.end(call_id="agent-root", result="done", seq=0)

    def _run_background(coro, *, description, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    monkeypatch.setattr(exec_mod, "fire_and_forget", _run_background)
    lifecycle = exec_mod._ExecutionLifecycle(
        tenant_name="contoso",
        run_id="run-experiment",
        runtime_call_id="agent-root",
    )
    request_task = asyncio.create_task(
        exec_mod.execute_prepared_run(
            delivery=det_mod.agent_turn_http_response,
            lifecycle=lifecycle,
            event_generator=_event_generator(),
            conversation_id="conv-experiment",
            message_id="msg-experiment",
            user_id="test-user",
            tenant_name="contoso",
            agent_id="agent-1",
            stream=False,
            surface="chat",
            schedule_memory=False,
            persist_error_on_failure=True,
            build_non_stream_response=AsyncMock(return_value={"run_status": "completed"}),
            detached_description="detached chat execution conv-experiment",
            cancel_on_request_cancel=cancel_callback,
        )
    )
    await asyncio.wait_for(execution_started.wait(), timeout=0.1)

    request_task.cancel()
    if cancel_delivery_fails:
        with pytest.raises(RuntimeError, match="cancel delivery failed"):
            await request_task
    else:
        with pytest.raises(asyncio.CancelledError):
            await request_task

    cancel_callback.assert_awaited_once_with()
    release_execution.set()
    await asyncio.gather(*background_tasks)


@pytest.mark.asyncio
async def test_lifecycle_releases_request_lock_when_conversation_lock_release_is_cancelled():
    from app import agent_start_service as exec_mod

    conversation_lock = AsyncMock()
    conversation_lock.release.side_effect = asyncio.CancelledError
    request_lock = AsyncMock()
    lifecycle = exec_mod._ExecutionLifecycle(
        tenant_name="contoso",
        conversation_turn_lock_lease=conversation_lock,
        lock_lease=request_lock,
    )

    with pytest.raises(asyncio.CancelledError):
        await lifecycle.release_lock_if_unhanded()

    request_lock.release.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_non_stream_run_closes_source_when_marker_projection_is_cancelled(monkeypatch):
    from app import agent_start_service as exec_mod
    from framework.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
    from framework.outbox_contract import HANDLER_COMPLETE_EXECUTION_PART

    marker_projection_started = asyncio.Event()
    source_closed = asyncio.Event()
    completion_payloads: list[tuple[str, dict[str, Any]]] = []

    async def _event_generator():
        try:
            yield {"type": "approval_required"}
        finally:
            source_closed.set()

    async def _block_marker_projection(**_kwargs):
        marker_projection_started.set()
        await asyncio.Event().wait()

    async def _capture_completion(handler_name: str, payload: dict[str, Any]) -> str:
        completion_payloads.append((handler_name, payload))
        return "outbox-row"

    finish_run_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime,
        "record_conversation_run_event_markers",
        _block_marker_projection,
    )
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    monkeypatch.setattr(direct_run_mod, "enqueue_outbox", _capture_completion)

    event_generator = direct_run_mod._direct_tool_persisting_stream(
        event_generator=_event_generator(),
        conversation_id="conv-approval",
        call_id="tool-approval",
        execution_part_started=True,
    )

    execution_task = asyncio.create_task(
        exec_mod.execute_non_stream_run(
            event_generator=event_generator,
            conversation_id="conv-approval",
            message_id="msg-approval",
            user_id="test-user",
            tenant_name="contoso",
            agent_id="agent-1",
            root_call_id="agent-root",
            run_id=None,
            schedule_memory=False,
            lock_lease=None,
            persist_error_on_failure=True,
            build_response=AsyncMock(),
        )
    )
    await asyncio.wait_for(marker_projection_started.wait(), timeout=0.1)
    execution_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await execution_task

    assert source_closed.is_set()
    # ``completed_at`` is the endpoint's own clock reading — stamped when the
    # tool finished so the outbox worker cannot date the row with its apply
    # time — and is pinned in ``test_trace_duration_excludes_waiting.py``. The
    # pop fails loudly if the producer stops sending it; this assertion is
    # about the cancellation mapping, so it compares everything else exactly.
    datetime.fromisoformat(completion_payloads[0][1].pop("completed_at"))
    assert completion_payloads == [
        (
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": build_execution_part_id("conv-approval", "tool-approval"),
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
    finish_run_mock.assert_awaited_once_with(
        run_id=None,
        status="cancelled",
        error_info=None,
    )


@pytest.mark.asyncio
async def test_non_stream_run_response_build_failure_after_finalize_does_not_corrupt_turn(monkeypatch):
    """A finalized run whose response builder then blips must not be reclassified failed.

    Regression: a successful non-stream run finalizes its run row to
    ``completed``; if the post-finalization response builder (a DB read in
    ``_chat_response_payload``) raises on a transient blip, the failure must
    surface to the caller WITHOUT overwriting the run status or persisting a
    spurious is_error assistant part onto the turn that actually succeeded.
    """
    from app import agent_start_service as exec_mod

    @contextlib.asynccontextmanager
    async def _noop_freshness(_run_id):
        yield

    async def _event_generator():
        yield {"type": "end", "seq": 1}

    finish_run_best_effort_mock = AsyncMock(return_value=None)
    persist_error_mock = AsyncMock(return_value=None)
    schedule_memory_mock = Mock()
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "conversation_run_freshness", _noop_freshness)
    monkeypatch.setattr(
        exec_mod.agent_chat_runtime, "derive_run_status_from_events", Mock(return_value=("completed", None))
    )
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_best_effort_mock)
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error_mock)
    monkeypatch.setattr(exec_mod, "schedule_memory_creation", schedule_memory_mock)

    build_error = RuntimeError("transient DB read blip while shaping response")

    async def _failing_build_response(_events, _final_status, _error_info):
        raise build_error

    with pytest.raises(RuntimeError) as exc_info:
        await exec_mod.execute_non_stream_run(
            event_generator=_event_generator(),
            conversation_id="conv-finalized",
            message_id="msg-finalized",
            user_id="test-user",
            tenant_name="contoso",
            agent_id="agent-1",
            root_call_id="agent-root",
            run_id="run-finalized",
            schedule_memory=True,
            lock_lease=None,
            persist_error_on_failure=True,
            build_response=_failing_build_response,
        )

    # The caller sees the response-shaping error.
    assert exc_info.value is build_error
    # The run finalized exactly once, to its true terminal status, via the
    # success path — the except clause must not re-finalize it to ``failed``.
    finish_run_best_effort_mock.assert_awaited_once_with(run_id="run-finalized", status="completed", error_info=None)
    # No spurious is_error part is persisted onto the successful turn.
    persist_error_mock.assert_not_awaited()
    # The successful run still scheduled sleep-time memory before response shaping.
    schedule_memory_mock.assert_called_once()


@pytest.mark.asyncio
async def test_non_stream_run_event_finalized_failure_persists_error_message(monkeypatch):
    """A failed run can finalize from an error event without the collector raising.

    That path still needs the durable error assistant row so conversation
    timeline/trace hydration has an assistant anchor for the hidden runtime
    phases.
    """
    from app import agent_start_service as exec_mod

    @contextlib.asynccontextmanager
    async def _noop_freshness(_run_id):
        yield

    async def _event_generator():
        yield {"type": "error", "seq": 1, "content": {"error_type": "LLMEmptyResponseError"}}

    error_info = {
        "error_type": "LLMEmptyResponseError",
        "error_message": "LLM returned neither content nor tool calls.",
        "root_call_id": "agent-root",
    }
    derive_status = Mock(return_value=("failed", error_info))
    persistence_order = []
    finish_run_best_effort_mock = AsyncMock(side_effect=lambda **_kwargs: persistence_order.append("settle"))
    persist_error_mock = AsyncMock(side_effect=lambda *_args, **_kwargs: persistence_order.append("persist"))
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "conversation_run_freshness", _noop_freshness)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "derive_run_status_from_events", derive_status)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_best_effort_mock)
    monkeypatch.setattr(
        shared_mod.ConversationService, "reserve_conversation_part_seq_block", AsyncMock(return_value=7)
    )
    monkeypatch.setattr(shared_mod.ExecutionService, "record_agent_text_segment", persist_error_mock)

    async def _build_response(_events, final_status, response_error_info):
        return {"run_status": final_status, "error": response_error_info}

    response = await exec_mod.execute_non_stream_run(
        event_generator=_event_generator(),
        conversation_id="conv-failed",
        message_id="msg-failed",
        user_id="test-user",
        tenant_name="contoso",
        agent_id="agent-1",
        root_call_id="agent-root",
        run_id="run-failed",
        schedule_memory=True,
        lock_lease=None,
        persist_error_on_failure=True,
        build_response=_build_response,
    )

    assert response == {"run_status": "failed", "error": error_info}
    assert persistence_order == ["persist", "settle"]
    derive_status.assert_called_once()
    finish_run_best_effort_mock.assert_awaited_once_with(run_id="run-failed", status="failed", error_info=error_info)
    persist_error_mock.assert_awaited_once()
    persisted = persist_error_mock.await_args.kwargs
    assert (persisted["conversation_id"], persisted["call_id"], persisted["seq"]) == ("conv-failed", "agent-root", 7)
    assert persisted["content"] == "**Error**: Agent run failed."
    assert persisted["extra_metadata"]["is_error"] is True
    assert persisted["extra_metadata"]["error_type"] == "LLMEmptyResponseError"
    assert persisted["extra_metadata"]["error_message"] == "LLM returned neither content nor tool calls."


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [RuntimeError, ReasoningNotSupportedError, ReasoningBudgetTooLargeError])
async def test_chat_releases_lock_on_unexpected_error_before_handoff(monkeypatch, error_class):
    from app import agent_start_service as exec_mod

    _, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        runtime_kwargs_error=error_class("runtime kwargs failure"),
    )

    expected_exception = HTTPException if error_class is RuntimeError else error_class
    with pytest.raises(expected_exception) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    if error_class is RuntimeError:
        assert exc_info.value.status_code == 500
    else:
        assert type(exc_info.value) is error_class
        settlement = exec_mod.agent_chat_runtime.settle_conversation_run.call_args.kwargs
        assert settlement["status"] == "failed"
        assert settlement["error_info"]["error_type"] == error_class.__name__
        assert settlement["error_info"]["error_category"] == (
            "validation_error" if error_class is ReasoningBudgetTooLargeError else "model_policy"
        )
    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )


@pytest.mark.asyncio
async def test_start_detached_agent_events_cleans_watchdog_and_generator_on_setup_failure(monkeypatch):

    class _ClosableStream:
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    stream = _ClosableStream()
    finish_watchdog = AsyncMock()

    def _raise_create_sse_response(_event_generator, **_kwargs):
        raise RuntimeError("sse setup failed")

    monkeypatch.setattr(det_mod, "register_detached_run_watchdog", AsyncMock(return_value=None))
    monkeypatch.setattr(det_mod, "finish_detached_run_watchdog", finish_watchdog)
    monkeypatch.setattr(det_mod, "create_sse_response", _raise_create_sse_response)

    async def _noop_run_detached(_relay):  # noqa: ANN001
        return None

    with pytest.raises(RuntimeError, match="sse setup failed"):
        await det_mod.start_detached_agent_events(
            delivery=det_mod.agent_turn_http_response,
            conversation_id="conv_detached_fail",
            root_call_id="root_detached_fail",
            event_generator=stream,
            run_detached=_noop_run_detached,
            description="detached setup failure",
        )

    finish_watchdog.assert_awaited_once_with("root_detached_fail")
    assert stream.closed is True


@pytest.mark.asyncio
async def test_start_detached_agent_events_queues_accepted_event_first(monkeypatch):

    captured: dict[str, Any] = {}
    accepted_event = {
        "type": "stream_accepted",
        "content": {
            "conversation_id": "conv_accept",
            "message_id": "msg_accept",
        },
    }

    async def _event_stream():
        yield {"type": "delta", "content": "later"}

    def _capture_create_sse_response(event_generator, **kwargs):  # noqa: ANN001
        captured["event_generator"] = event_generator
        captured["kwargs"] = kwargs
        return {"stream": True}

    monkeypatch.setattr(det_mod, "register_detached_run_watchdog", AsyncMock(return_value=None))
    monkeypatch.setattr(det_mod, "create_sse_response", _capture_create_sse_response)
    monkeypatch.setattr(det_mod, "fire_and_forget", _close_fire_and_forget)

    async def _noop_run_detached(_relay):  # noqa: ANN001
        return None

    response = await det_mod.start_detached_agent_events(
        delivery=det_mod.agent_turn_http_response,
        conversation_id="conv_accept",
        root_call_id="root_accept",
        event_generator=_event_stream(),
        run_detached=_noop_run_detached,
        accepted_event=accepted_event,
        description="detached accepted event",
    )

    assert response == {"stream": True}
    assert captured["kwargs"]["cancel_on_disconnect"] is False
    stream = captured["event_generator"]
    iterator = stream.__aiter__()
    try:
        first_event = await asyncio.wait_for(anext(iterator), timeout=1)
    finally:
        await iterator.aclose()
    assert first_event is accepted_event


@pytest.mark.asyncio
async def test_finish_preflight_detached_stream_does_not_raise_on_lock_release_failure(monkeypatch):

    relay = agent_chat_execution._DetachedSseRelay(
        root_call_id="root_preflight_cleanup", conversation_id="conv_cleanup"
    )
    release_lock_mock = AsyncMock(side_effect=RuntimeError("redis unavailable"))
    finish_watchdog_mock = AsyncMock(return_value=None)
    record_request_lock_releases(monkeypatch, release_lock_mock)
    monkeypatch.setattr(det_mod, "finish_detached_run_watchdog", finish_watchdog_mock)

    await det_mod._finish_preflight_detached_stream(
        relay=relay,
        root_call_id="root_preflight_cleanup",
        lock_lease=RequestLockLease(
            tenant_id="contoso",
            conversation_id="conv_cleanup",
            message_id="msg_cleanup",
            owner_token="owner-token",
        ),
    )

    release_lock_mock.assert_awaited_once_with(
        "contoso",
        "conv_cleanup",
        "msg_cleanup",
        owner_token="owner-token",
    )
    finish_watchdog_mock.assert_awaited_once_with("root_preflight_cleanup")


@pytest.mark.asyncio
async def test_chat_finalizes_conversation_run_on_cancellation_before_handoff(monkeypatch):
    from app import agent_start_service as exec_mod

    class _CancellingAgent(_FakeAgent):
        async def run(self, **kwargs):  # noqa: ANN003
            self.run_kwargs.append(kwargs)
            raise asyncio.CancelledError()
            if False:  # pragma: no cover
                yield None

    start_run_mock = AsyncMock(return_value="run-chat-cancelled")
    finish_run_mock = AsyncMock(return_value=None)
    _, release_lock_mock = _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        fake_agent=_CancellingAgent(),
    )
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", start_run_mock)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)

    with pytest.raises(asyncio.CancelledError):
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    release_lock_mock.assert_awaited_once_with(
        "contoso", "conv-lock:agent:AnyAgent", "msg-lock", owner_token=TEST_LOCK_OWNER
    )
    finish_run_mock.assert_awaited_once_with(
        run_id=start_run_mock.await_args.kwargs["run_id"],
        status="cancelled",
        error_info=None,
    )


def _continuation_conversation_result(exec_mod, *, conversation_id: str = "conv-lock"):
    """Resolve to an existing (not newly created) conversation for serialization tests."""
    return exec_mod.ConversationResolveResult(
        was_created=False,
        conversation=SimpleNamespace(
            id=conversation_id,
            agent_id="AnyAgent",
            origin_type="user_chat",
            origin_metadata=None,
            title=None,
            metadata={},
        ),
    )


@pytest.mark.asyncio
async def test_chat_second_turn_with_different_message_id_gets_turn_in_flight(monkeypatch):
    """A concurrent second send (different message_id) to a conversation that already
    has an in-flight run is rejected with ``turn_in_flight`` carrying the active run
    reference — while the first send is untouched."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=_continuation_conversation_result(exec_mod),
    )
    active_run = SimpleNamespace(id="run-active", root_call_id="root-active", status="running")
    _fake_replay_reads(monkeypatch, in_flight_runs=(active_run,))

    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, message_id="msg-second"),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.details["error_code"] == exec_mod.ERROR_CODE_TURN_IN_FLIGHT
    assert exc_info.value.details["run_id"] == "run-active"
    assert exc_info.value.details["root_call_id"] == "root-active"
    assert exc_info.value.code == exec_mod.ERROR_CODE_TURN_IN_FLIGHT  # sent as X-AgentFlow-Error-Code


@pytest.mark.asyncio
async def test_chat_continuation_with_no_in_flight_run_proceeds(monkeypatch):
    """The serialization guard must not block a continuation when no run is in flight:
    this is the first send that the ``turn_in_flight`` test's second send races."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=_continuation_conversation_result(exec_mod),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")


@pytest.mark.asyncio
async def test_chat_concurrent_conversation_turn_lock_rejects_second_submit(monkeypatch):
    """Two simultaneous submits with different message_ids must not both pass the
    check-then-create window: the loser of the conversation-turn lock gets a 409
    before its run row is created, closing the interleaving-seq race."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(
        monkeypatch,
        exec_mod,
        lock_acquired=True,
        ensure_conversation_result=_continuation_conversation_result(exec_mod),
    )
    monkeypatch.setattr(prep_mod, "rebuild_root_history", AsyncMock(return_value=[]))
    # The harness reports no in-flight run row yet (the race window), so the lock is the only guard.

    # First call to the conversation-turn lock acquires; second loses.
    lock_results = iter([True, False])

    async def _turn_lock(*, tenant_id, conversation_id, message_id, ttl_sec):  # noqa: ANN001
        granted = next(lock_results) if message_id == exec_mod.CONVERSATION_TURN_LOCK_MESSAGE else True
        if not granted:
            return None
        return await grant_request_lock(
            tenant_id=tenant_id, conversation_id=conversation_id, message_id=message_id, ttl_sec=ttl_sec
        )

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _turn_lock)

    # Winner proceeds and completes normally.
    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, message_id="msg-winner", stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )
    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-winner")

    # Loser is rejected with the shared duplicate code before any run row exists.
    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            _build_request(exec_mod, message_id="msg-loser", stream=False),
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.details["error_code"] == exec_mod.ERROR_CODE_DUPLICATE_IN_FLIGHT


@pytest.mark.asyncio
async def test_chat_first_message_without_conversation_id_locks_on_message_id(monkeypatch):
    """A retried first message (no conversation_id) must still be deduped on its
    tenant-scoped message_id so it cannot create a second conversation + double-bill."""
    from app import agent_start_service as exec_mod

    resolve_calls = 0

    async def _resolve(**kwargs):  # noqa: ARG001
        nonlocal resolve_calls
        resolve_calls += 1
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None, id="conv-new", origin_type="user_chat", origin_metadata=None, title=None, metadata={}
            ),
        )

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _resolve)

    captured_keys: list[tuple[str | None, str]] = []

    async def _lock(*, tenant_id, conversation_id, message_id, ttl_sec):  # noqa: ANN001
        captured_keys.append((conversation_id, message_id))
        # First acquire succeeds; the immediate retry on the same key is a duplicate.
        if captured_keys.count((conversation_id, message_id)) != 1:
            return None
        return await grant_request_lock(
            tenant_id=tenant_id, conversation_id=conversation_id, message_id=message_id, ttl_sec=ttl_sec
        )

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)

    # First message: no continuation token (conversation_id omitted).
    request = _build_request(exec_mod, stream=False, conversation_id=None)

    response = await agent_chat_execution.start_agent_chat(
        request,
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )
    _assert_non_stream_response(response, conversation_id="conv-new", message_id="msg-lock")

    # The first message locked on the per-user new-thread namespace, not the
    # conversation id — the user segment keeps two users in one tenant who reuse
    # the same client message_id from colliding.
    new_thread_key = f"{exec_mod._NEW_THREAD_LOCK_NAMESPACE}:{TEST_USER.user_id}:agent:AnyAgent"
    assert (new_thread_key, "msg-lock") in captured_keys

    # A retry with the same message_id and no conversation_id is rejected before it
    # can resolve (create) a second conversation.
    resolve_calls_before_retry = resolve_calls
    retry = _build_request(exec_mod, stream=False, conversation_id=None)
    with pytest.raises(HTTPException) as exc_info:
        await agent_chat_execution.start_agent_chat(
            retry,
            delivery=det_mod.agent_turn_http_response,
            id="AnyAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.details["error_code"] == exec_mod.ERROR_CODE_DUPLICATE_IN_FLIGHT
    assert resolve_calls == resolve_calls_before_retry  # No second conversation created.


@pytest.mark.asyncio
async def test_chat_agent_default_kb_timeout_warns_model_and_client(monkeypatch):
    """An agent-default KB search timeout (no explicit ``knowledge_bases``) must
    inject a ``<context_loading_warnings>`` block for the model AND record a
    ``context_warnings`` payload for the client, while excluding the current-turn
    reminder from persisted replay input."""
    from app import agent_start_service as exec_mod

    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    _patch_common_chat_dependencies.last_agent.config.retrieval_mode = "both"

    # Agent has a default KB, but the search hangs past the timeout.
    monkeypatch.setattr(
        "app.agent_chat_execution.resolve_requested_agent_knowledge_base_scope",
        AsyncMock(return_value=["kb-agent-default"]),
    )

    async def _hanging_kb_search(**kwargs):  # noqa: ANN003, ARG001
        await asyncio.Event().wait()

    _patch_kb_search(monkeypatch, _hanging_kb_search)
    monkeypatch.setattr(prep_mod, "GATHER_TIMEOUT_KB_SEARCH", 0.01)

    captured: dict[str, Any] = {}

    async def _capture_reserve(**kwargs):
        captured.update(kwargs)
        return 0, None

    monkeypatch.setattr(prep_mod, "reserve_seq_and_persist_user_message", _capture_reserve)

    response = await agent_chat_execution.start_agent_chat(
        # No ``knowledge_bases`` on the request — the KBs are the agent's defaults.
        _build_request(exec_mod, stream=False),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")

    assert captured["message_id"] == "msg-lock"
    turn_metadata = _patch_common_chat_dependencies.last_persist_kwargs["user_turn_metadata"]
    assert turn_metadata is not None
    codes = {warning["code"] for warning in turn_metadata["context_warnings"]}
    assert "search_timeout" in codes
    assert any(w["source"] == "knowledge_bases" for w in turn_metadata["context_warnings"])

    turn_input = captured["turn_input"]
    rendered = json.dumps(turn_input)
    assert "<context_loading_warnings>" not in rendered
    assert "knowledge_bases (search_timeout)" not in rendered


SECOND_TENANT_USER = authenticated_principal_fixture(
    user_id="other-user",
    email="other.tester@example.com",
    tenant_name="contoso",
    name="Other Tester",
)


@pytest.mark.asyncio
async def test_chat_new_thread_lock_is_per_user_so_two_users_same_message_id_both_proceed(monkeypatch):
    """Two DIFFERENT users in the SAME tenant who start a new thread with the
    SAME client-supplied ``message_id`` must BOTH be admitted.

    The new-thread dedup lock keys on ``__agentflow_new_thread__:{user_id}`` (not
    just the message_id), so user B is not rejected as a duplicate of user A's
    still-in-flight first message. This drives the real request-lock algorithm
    through its deterministic local backend; Redis lifecycle coverage belongs
    to the dedicated Redis tests.
    """
    from app import agent_start_service as exec_mod
    from config import settings as config_settings
    from framework.execution import request_lock

    monkeypatch.setattr(config_settings.settings, "REDIS_URL", None)

    # Patch everything EXCEPT the request lock so its real keying logic arbitrates.
    _patch_common_chat_dependencies(monkeypatch, exec_mod, lock_acquired=True)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", request_lock.try_acquire_request_lock)
    monkeypatch.setattr(request_dedup_module, "get_shared_redis", AsyncMock(return_value=None))

    resolved_ids: list[str] = []

    async def _resolve(**kwargs):  # noqa: ARG001
        conv_id = f"conv-new-{len(resolved_ids)}"
        resolved_ids.append(conv_id)
        return exec_mod.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(
                agent_id=None, id=conv_id, origin_type="user_chat", origin_metadata=None, title=None, metadata={}
            ),
        )

    monkeypatch.setattr(exec_mod, "resolve_or_create_conversation", _resolve)

    # Same client message_id, no conversation id → both are "first messages".
    user_a_request = _build_request(exec_mod, stream=False, conversation_id=None, message_id="shared-msg")
    user_b_request = _build_request(exec_mod, stream=False, conversation_id=None, message_id="shared-msg")

    response_a = await agent_chat_execution.start_agent_chat(
        user_a_request,
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )
    response_b = await agent_chat_execution.start_agent_chat(
        user_b_request,
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=SECOND_TENANT_USER,
        credentials=None,
    )

    # Both users were admitted and each got their own conversation — no
    # cross-user 409 dropped user B's message.
    assert response_a["success"] is True
    assert response_b["success"] is True
    assert len(resolved_ids) == 2

    # The two new-thread lock keys differ only by user segment.
    key_a = exec_mod._chat_request_lock_conversation_id(
        None,
        user_id=TEST_USER.user_id,
        agent_id="MainAgent",
    )
    key_b = exec_mod._chat_request_lock_conversation_id(
        None,
        user_id=SECOND_TENANT_USER.user_id,
        agent_id="MainAgent",
    )
    assert key_a != key_b
    assert key_a == f"{exec_mod._NEW_THREAD_LOCK_NAMESPACE}:{TEST_USER.user_id}:agent:MainAgent"


@pytest.mark.asyncio
async def test_direct_subagent_second_turn_with_different_message_id_gets_turn_in_flight(monkeypatch):
    """The direct sub-agent endpoint serializes turns on an existing conversation
    the same way chat does: a concurrent second send with a DIFFERENT message_id
    to a conversation that already has an in-flight run is rejected with
    ``turn_in_flight`` (porting ``guard_conversation_turn_serialization``)."""
    from app import agent_start_service as exec_mod

    class _FakeSubAgent:
        name = "TestSubAgent"
        role = ExecutionType.SUB_AGENT
        _db_agent_id = "sub-agent-db-id"
        config = SimpleNamespace(
            available=True,
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
        )

        def resolve_selected_tool_names(self, selected_tools, **_kwargs):  # noqa: ANN001
            return set(selected_tools or [])

        async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:  # noqa: ARG002
            return frozenset()

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), SimpleNamespace(name="ParentAgent", _active_sub_agent_fingerprints=None)

    async def _fake_require_sub_agent(_agent, _subagent_id):  # noqa: ARG001
        return _FakeSubAgent()

    async def _fake_resolve_or_create_conversation(**kwargs):  # noqa: ARG001
        # Existing conversation (was_created=False) so the guard engages.
        return exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                agent_id=None, id="conv-existing", origin_type="user_chat", origin_metadata=None, title=None
            ),
        )

    monkeypatch.setattr(sub_start_mod, "init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(sub_start_mod, "require_sub_agent", _fake_require_sub_agent)
    monkeypatch.setattr(sub_start_mod, "resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    _fake_replay_reads(monkeypatch)
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", AsyncMock(side_effect=grant_request_lock))
    record_request_lock_releases(monkeypatch, AsyncMock(return_value=None))
    # An in-flight run already exists on the conversation → second turn rejected.
    active_run = SimpleNamespace(id="run-active", root_call_id="root-active", status="running")
    _fake_replay_reads(monkeypatch, in_flight_runs=(active_run,))
    monkeypatch.setattr(exec_mod.ConversationService, "reap_orphaned_run", AsyncMock(return_value=None))

    request = sub_start_mod.SubAgentCallRequest(
        message="second concurrent turn",
        conversation_id="conv-existing",
        message_id="msg-second",
        stream=False,
    )

    with pytest.raises(HTTPException) as exc_info:
        await sub_start_mod.start_sub_agent(
            request,
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.details["error_code"] == exec_mod.ERROR_CODE_TURN_IN_FLIGHT
    assert exc_info.value.details["run_id"] == "run-active"
    assert exc_info.value.details["root_call_id"] == "root-active"
    assert exc_info.value.code == exec_mod.ERROR_CODE_TURN_IN_FLIGHT  # sent as X-AgentFlow-Error-Code


@pytest.mark.asyncio
async def test_direct_subagent_concurrent_conversation_turn_lock_rejects_second_submit(monkeypatch):
    """Two simultaneous direct sub-agent submits with different message_ids to the
    same existing conversation must not both pass the check-then-create window:
    the loser of the conversation-turn lock gets a 409 before its run row exists,
    closing the interleaving-seq race (same guard the chat endpoint uses)."""
    from app import agent_start_service as exec_mod

    class _FakeSubAgent:
        name = "TestSubAgent"
        role = ExecutionType.SUB_AGENT
        _db_agent_id = "sub-agent-db-id"
        config = SimpleNamespace(
            available=True,
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
        )

        def resolve_selected_tool_names(self, selected_tools, **_kwargs):  # noqa: ANN001
            return set(selected_tools or [])

        async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:  # noqa: ARG002
            return frozenset()

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), SimpleNamespace(name="ParentAgent", _active_sub_agent_fingerprints=None)

    async def _fake_require_sub_agent(_agent, _subagent_id):  # noqa: ARG001
        return _FakeSubAgent()

    async def _fake_resolve_or_create_conversation(**kwargs):  # noqa: ARG001
        return exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                agent_id=None, id="conv-existing", origin_type="user_chat", origin_metadata=None, title=None
            ),
        )

    monkeypatch.setattr(sub_start_mod, "init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(sub_start_mod, "require_sub_agent", _fake_require_sub_agent)
    monkeypatch.setattr(sub_start_mod, "resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    # No in-flight run row yet (the race window) → the lock is the only guard.
    _fake_replay_reads(monkeypatch)
    record_request_lock_releases(monkeypatch, AsyncMock(return_value=None))

    # Per-turn request lock always grants (different message_ids); the
    # conversation-turn lock grants once then denies the second submit.
    turn_lock_results = iter([True, False])

    async def _lock(*, tenant_id, conversation_id, message_id, ttl_sec):  # noqa: ANN001
        granted = next(turn_lock_results) if message_id == exec_mod.CONVERSATION_TURN_LOCK_MESSAGE else True
        if not granted:
            return None
        return await grant_request_lock(
            tenant_id=tenant_id, conversation_id=conversation_id, message_id=message_id, ttl_sec=ttl_sec
        )

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    # Stop the winner right after the guard so the test only exercises serialization.
    stop = RuntimeError("stop after guard")
    monkeypatch.setattr(exec_mod, "apply_agent_defaults", Mock(side_effect=stop))

    base_kwargs = {
        "id": "ParentAgent",
        "subagent_id": "TestSubAgent",
        "current_user": TEST_USER,
        "credentials": None,
    }

    # Winner passes the guard, then hits the deliberate stop (500).
    with pytest.raises(HTTPException) as winner_exc:
        await sub_start_mod.start_sub_agent(
            sub_start_mod.SubAgentCallRequest(
                message="first", conversation_id="conv-existing", message_id="msg-winner", stream=False
            ),
            delivery=det_mod.agent_turn_http_response,
            **base_kwargs,
        )
    assert winner_exc.value.status_code == 500

    # Loser is rejected by the conversation-turn lock before any run row exists.
    with pytest.raises(HTTPException) as loser_exc:
        await sub_start_mod.start_sub_agent(
            sub_start_mod.SubAgentCallRequest(
                message="second", conversation_id="conv-existing", message_id="msg-loser", stream=False
            ),
            delivery=det_mod.agent_turn_http_response,
            **base_kwargs,
        )
    assert loser_exc.value.status_code == 409
    assert loser_exc.value.details["error_code"] == exec_mod.ERROR_CODE_DUPLICATE_IN_FLIGHT


def _patch_direct_subagent_execution_deps(
    monkeypatch,
    exec_mod,
    *,
    prepare_error=None,
):
    """Patch run_sub_agent_directly's dependencies up to and through execution.

    Resolution reports an existing conversation (was_created=False) so the
    direct sub-agent endpoint exercises the duplicate-replay and shielded
    execution paths it shares with chat.
    """

    class _FakeSubAgent:
        name = "TestSubAgent"
        role = ExecutionType.SUB_AGENT
        _db_agent_id = "sub-agent-db-id"
        config = SimpleNamespace(
            available=True,
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
        )

        def resolve_selected_tool_names(self, selected_tools, *, request_context=None):  # noqa: ANN001
            return set(selected_tools or [])

        def execute_as_tool(self, **kwargs):  # noqa: ANN003
            _patch_direct_subagent_execution_deps.last_execute_kwargs = dict(kwargs)

            async def _events():
                if False:
                    yield None

            return _events()

    async def _fake_init_authenticated_request(*, current_user, credentials, agent_id, timings_ms=None):  # noqa: ARG001
        return user_settings_fixture(), SimpleNamespace(name="ParentAgent", _active_sub_agent_fingerprints=None)

    async def _fake_require_sub_agent(_agent, _subagent_id):  # noqa: ARG001
        return _FakeSubAgent()

    async def _fake_resolve_or_create_conversation(**kwargs):
        return exec_mod.ConversationResolveResult(
            was_created=False,
            conversation=SimpleNamespace(
                agent_id=None,
                id=kwargs.get("requested_conversation_id") or "conv-subagent",
                origin_type="user_chat",
                origin_metadata=None,
                title=None,
            ),
        )

    async def _fake_resolve_kb_scope(**kwargs):
        requested = kwargs.get("requested_kb_ids")
        return None if requested is None else list(requested)

    async def _fake_prepare(**kwargs):
        _patch_direct_subagent_execution_deps.last_prepare_kwargs = dict(kwargs)
        if prepare_error is not None:
            raise prepare_error
        return prep_mod.ChatRunPreparation(
            agent_input="hi",
            capability_query="hi",
            request_context=RuntimeContext(memory_enabled=True),
            conversation_history=[],
            should_auto_title=False,
            schedule_memory=False,
            initial_seq=0,
            seq_block_end=0 + 65535,
            user_seq=-1,
        )

    async def _fake_admit(**kwargs):
        request = kwargs["request"]
        return prep_mod.AdmittedChatInput(
            conversation_id=kwargs["conversation_id"],
            message_id=kwargs["message_id"],
            root_call_id=kwargs["root_call_id"],
            content=request.message,
            initial_seq=0,
            seq_block_end=0 + 65535,
            user_seq=-1,
            started_at=None,
            file_contents=[],
            retrieval_mode=request.retrieval_mode or "both",
        )

    release_lock_mock = AsyncMock(return_value=None)
    finish_run_mock = AsyncMock(return_value=None)
    guardrail_execution_plan = object()
    prepare_prompt_guardrails = AsyncMock(return_value=guardrail_execution_plan)

    monkeypatch.setattr(sub_start_mod, "init_authenticated_request", _fake_init_authenticated_request)
    monkeypatch.setattr(sub_start_mod, "require_sub_agent", _fake_require_sub_agent)
    monkeypatch.setattr(sub_start_mod, "resolve_or_create_conversation", _fake_resolve_or_create_conversation)
    # The conversation resolves to an existing thread (was_created=False), so the
    # turn-serialization guard runs — report no in-flight run so it proceeds.
    _fake_replay_reads(monkeypatch)
    monkeypatch.setattr(sub_start_mod, "resolve_requested_agent_knowledge_base_scope", _fake_resolve_kb_scope)
    monkeypatch.setattr(sub_start_mod, "prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None))
    monkeypatch.setattr(sub_start_mod, "prepare_agent_chat_run", _fake_prepare)
    monkeypatch.setattr(sub_start_mod, "admit_agent_chat_input", _fake_admit)
    monkeypatch.setattr(sub_start_mod, "prepare_prompt_guardrails", prepare_prompt_guardrails)
    monkeypatch.setattr(sub_start_mod, "build_runtime_kwargs", lambda request, **kwargs: {})  # noqa: ARG005
    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", AsyncMock(side_effect=grant_request_lock))
    record_request_lock_releases(monkeypatch, release_lock_mock)
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "start_conversation_run", AsyncMock(return_value="run-subagent"))
    monkeypatch.setattr(exec_mod.agent_chat_runtime, "settle_conversation_run", finish_run_mock)
    patch_root_turn_ownership(monkeypatch, exec_mod, direct_mod=sub_start_mod)
    _patch_direct_subagent_execution_deps.last_prepare_kwargs = {}
    _patch_direct_subagent_execution_deps.last_execute_kwargs = {}
    _patch_direct_subagent_execution_deps.guardrail_execution_plan = guardrail_execution_plan
    return release_lock_mock, finish_run_mock


@pytest.mark.asyncio
async def test_direct_subagent_executes_the_prepared_run_with_prompt_guardrails(monkeypatch):
    from app import agent_start_service as exec_mod

    _patch_direct_subagent_execution_deps(monkeypatch, exec_mod)

    async def _execute_prepared_run(**kwargs):
        async for _event in kwargs["event_generator"]:
            pass
        return {"ok": True}

    execute_prepared_run = AsyncMock(side_effect=_execute_prepared_run)
    monkeypatch.setattr(sub_start_mod, "execute_prepared_run", execute_prepared_run)

    response = await sub_start_mod.start_sub_agent(
        sub_start_mod.SubAgentCallRequest(
            message="hi", conversation_id="conv-subagent", message_id="msg-goal", stream=False
        ),
        delivery=det_mod.agent_turn_http_response,
        id="ParentAgent",
        subagent_id="TestSubAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == {"ok": True}
    execute_prepared_run.assert_awaited_once()
    prepared_root_call_id = _patch_direct_subagent_execution_deps.last_prepare_kwargs["root_call_id"]
    start_run_call = exec_mod.agent_chat_runtime.start_conversation_run.await_args
    assert prepared_root_call_id == start_run_call.kwargs["root_call_id"]
    assert prepared_root_call_id.startswith("subagent_")
    guardrail_call = sub_start_mod.prepare_prompt_guardrails.await_args
    assert guardrail_call.kwargs["user_id"] == TEST_USER.user_id
    assert guardrail_call.kwargs["agent_id"] == "sub-agent-db-id"
    assert guardrail_call.kwargs["conversation_id"] == "conv-subagent"
    assert guardrail_call.kwargs["message_id"] == "msg-goal"
    assert guardrail_call.kwargs["run_id"] == "run-subagent"
    assert guardrail_call.kwargs["user_text"] == "hi"
    execute_kwargs = _patch_direct_subagent_execution_deps.last_execute_kwargs
    assert execute_kwargs["seq_block_end"] == 65535
    assert execute_kwargs["guardrail_execution_plan"] is _patch_direct_subagent_execution_deps.guardrail_execution_plan
    assert execute_kwargs["prompt_background_job_scheduled"] is True
    assert execute_kwargs["guardrail_run_id"] == "run-subagent"
    assert execute_kwargs["guardrail_user_prompt"] == "hi"


@pytest.mark.asyncio
async def test_direct_subagent_duplicate_retry_returns_replay_payload(monkeypatch):
    """A duplicate-part retry that loses the insert race replays the completed
    assistant turn instead of surfacing a raw 409 (item 3)."""
    from app import agent_start_service as exec_mod

    duplicate_error = exec_mod.conflict_error(
        error_code=exec_mod.ERROR_CODE_ALREADY_PROCESSED,
        message="Message has already been processed. Reconnect to the conversation stream.",
    )
    release_lock_mock, finish_run_mock = _patch_direct_subagent_execution_deps(monkeypatch, exec_mod)
    admission = AsyncMock(side_effect=duplicate_error)
    adoption = AsyncMock(side_effect=AssertionError("Accepted duplicate cannot acquire a new run/lease"))
    monkeypatch.setattr(sub_start_mod, "admit_agent_chat_input", admission)
    monkeypatch.setattr(sub_start_mod, "adopt_direct_root", adoption)
    replay_payload = {
        "success": True,
        "events": [],
        "conversation_id": "conv-subagent",
        "message_id": "msg-dup",
        "already_processed": True,
        "in_progress": False,
        "run_status": "completed",
        "error": None,
        "assistant_message": "already answered",
        "assistant_part_id": "part-1",
    }
    _fake_replay_reads(
        monkeypatch,
        lookups=(False, True),
        replay_run=_replay_run(status="completed"),
        conversation_id="conv-subagent",
        assistant_text=("part-1", "already answered"),
    )

    response = await sub_start_mod.start_sub_agent(
        sub_start_mod.SubAgentCallRequest(
            message="hi", conversation_id="conv-subagent", message_id="msg-dup", stream=False
        ),
        delivery=det_mod.agent_turn_http_response,
        id="ParentAgent",
        subagent_id="TestSubAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == replay_payload
    admission.assert_awaited_once()
    adoption.assert_not_awaited()
    finish_run_mock.assert_not_awaited()
    # Existing conversation → the turn-serialization guard also releases its
    # conversation-scoped lease, so the per-turn request lock release is one of two.
    release_lock_mock.assert_any_await("contoso", "conv-subagent", "msg-dup", owner_token=TEST_LOCK_OWNER)


@pytest.mark.asyncio
async def test_direct_subagent_completed_retry_replays_before_guard_preflight_or_sync(monkeypatch):
    """A completed retry returns before any existing-conversation mutation path."""
    from app import agent_start_service as exec_mod

    _patch_direct_subagent_execution_deps(monkeypatch, exec_mod)
    replay_payload = {
        "success": True,
        "events": [],
        "conversation_id": "conv-subagent",
        "message_id": "msg-completed",
        "already_processed": True,
        "in_progress": False,
        "run_status": "completed",
        "error": None,
    }
    guard = AsyncMock()
    complete_preflight = AsyncMock()
    _fake_replay_reads(
        monkeypatch, lookups=(True,), replay_run=_replay_run(status="completed"), conversation_id="conv-subagent"
    )
    monkeypatch.setattr(sub_start_mod, "guard_conversation_turn_serialization", guard)
    monkeypatch.setattr(sub_start_mod, "complete_tool_preflight_and_origin_sync", complete_preflight)

    response = await sub_start_mod.start_sub_agent(
        sub_start_mod.SubAgentCallRequest(
            message="hi",
            conversation_id="conv-subagent",
            message_id="msg-completed",
            stream=False,
        ),
        delivery=det_mod.agent_turn_http_response,
        id="ParentAgent",
        subagent_id="TestSubAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    assert response == replay_payload
    guard.assert_not_awaited()
    complete_preflight.assert_not_awaited()
    assert _patch_direct_subagent_execution_deps.last_prepare_kwargs == {}


@pytest.mark.asyncio
async def test_direct_subagent_non_stream_survives_client_disconnect(monkeypatch):
    """A client disconnect cancels only the request handler; the shielded
    sub-agent run completes, finalizes, and releases the dedup lock (item 2)."""
    from app import agent_start_service as exec_mod

    release_lock_mock, finish_run_mock = _patch_direct_subagent_execution_deps(monkeypatch, exec_mod)
    adopted = _patch_disconnect_seams(monkeypatch, exec_mod)

    collect_started = asyncio.Event()
    release_collect = asyncio.Event()

    async def _gated_collect(gen, **_kwargs):
        async for _ in gen:
            pass
        collect_started.set()
        await release_collect.wait()
        return []

    monkeypatch.setattr(exec_mod, "collect_events_to_json", _gated_collect)

    request_task = asyncio.create_task(
        sub_start_mod.start_sub_agent(
            sub_start_mod.SubAgentCallRequest(
                message="hi", conversation_id="conv-subagent", message_id="msg-sa", stream=False
            ),
            delivery=det_mod.agent_turn_http_response,
            id="ParentAgent",
            subagent_id="TestSubAgent",
            current_user=TEST_USER,
            credentials=None,
        )
    )
    await asyncio.wait_for(collect_started.wait(), timeout=2)
    request_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    # The conversation-turn lock is released eagerly once the run row exists, but
    # the per-turn dedup lock (msg-sa) must stay held until the shielded run
    # finishes so a fast-follow retry can't double-process the disconnected turn.
    main_lock_release = call("contoso", "conv-subagent", "msg-sa", owner_token=TEST_LOCK_OWNER)
    finish_run_mock.assert_not_awaited()
    assert main_lock_release not in release_lock_mock.await_args_list

    release_collect.set()
    orphaned = [task for description, task in adopted if description.startswith("client-disconnected")]
    assert len(orphaned) == 1
    await asyncio.wait_for(orphaned[0], timeout=2)

    finish_run_mock.assert_awaited_once_with(run_id="run-subagent", status="completed", error_info=None)
    assert release_lock_mock.await_args_list.count(main_lock_release) == 1


def _fake_sse_lease() -> SimpleNamespace:
    """A slot lease that records its own release, like ``SseSlotLease`` does."""
    lease = SimpleNamespace(released=False)
    lease.release = lambda: setattr(lease, "released", True)
    return lease


@pytest.mark.asyncio
async def test_request_lock_and_sse_slot_are_acquired_concurrently(monkeypatch):
    """Two independent Redis admissions must not cost two serial round trips.

    The lock waits for the slot acquisition to have *started*. Under serial
    acquisition the slot never starts until the lock returns, so this deadlocks
    out; under a gather both are in flight at once.
    """
    slot_started = asyncio.Event()
    lease = _fake_sse_lease()

    async def _lock(**kwargs):
        await asyncio.wait_for(slot_started.wait(), timeout=2)
        return await grant_request_lock(**kwargs)

    async def _slot(**_kwargs):
        slot_started.set()
        await asyncio.sleep(0)
        return lease

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    monkeypatch.setattr(exec_mod, "acquire_sse_slot_or_503", _slot)

    lifecycle = await exec_mod._acquire_request_lock_and_slot(
        current_user=TEST_USER,
        stream=True,
        lock_conversation_id="conv-gather",
        lock_message_id="msg-gather",
        lock_ttl_sec=30,
        duplicate_detail="duplicate",
    )

    assert lifecycle.sse_lease is lease
    assert lifecycle.lock_lease is not None
    assert lease.released is False


@pytest.mark.asyncio
async def test_lost_request_lock_releases_the_sse_slot(monkeypatch):
    """Losing the dedup race must not strand the slot the gather already took."""
    lease = _fake_sse_lease()
    release_lock_mock = AsyncMock(return_value=None)

    async def _lock(**_kwargs):
        return None

    async def _slot(**_kwargs):
        return lease

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    monkeypatch.setattr(exec_mod, "acquire_sse_slot_or_503", _slot)
    record_request_lock_releases(monkeypatch, release_lock_mock)

    with pytest.raises(HTTPException) as excinfo:
        await exec_mod._acquire_request_lock_and_slot(
            current_user=TEST_USER,
            stream=True,
            lock_conversation_id="conv-dup",
            lock_message_id="msg-dup",
            lock_ttl_sec=30,
            duplicate_detail="duplicate submit",
        )

    assert excinfo.value.status_code == 409
    assert lease.released is True
    # The lock was never ours, so nothing may release it on the loser's behalf.
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_sse_slot_rejection_releases_the_request_lock(monkeypatch):
    """The reverse order: the slot refuses, so the lock the gather took goes back."""
    release_lock_mock = AsyncMock(return_value=None)

    async def _lock(**kwargs):
        return await grant_request_lock(**kwargs)

    async def _slot(**_kwargs):
        raise HTTPException(status_code=503, detail="no slots")

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    monkeypatch.setattr(exec_mod, "acquire_sse_slot_or_503", _slot)
    record_request_lock_releases(monkeypatch, release_lock_mock)

    with pytest.raises(HTTPException) as excinfo:
        await exec_mod._acquire_request_lock_and_slot(
            current_user=TEST_USER,
            stream=True,
            lock_conversation_id="conv-slot",
            lock_message_id="msg-slot",
            lock_ttl_sec=30,
            duplicate_detail="duplicate submit",
        )

    assert excinfo.value.status_code == 503
    release_lock_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelling_the_gather_releases_the_slot_the_lock_never_needed(monkeypatch):
    """A client that disconnects mid-admission must not strand the taken slot.

    The slot lands while the lock round trip is still in flight, so the gather
    is cancelled with an acquisition held that no awaited return value will ever
    describe. Only the lifecycle knows about it, and only the unwind can free
    it — otherwise the slot stays consumed until its TTL.
    """
    lease = _fake_sse_lease()
    release_lock_mock = AsyncMock(return_value=None)
    slot_taken = asyncio.Event()

    async def _lock(**_kwargs):
        await asyncio.Event().wait()  # never returns; cancelled below
        raise AssertionError("unreachable")

    async def _slot(**_kwargs):
        slot_taken.set()
        return lease

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    monkeypatch.setattr(exec_mod, "acquire_sse_slot_or_503", _slot)
    record_request_lock_releases(monkeypatch, release_lock_mock)

    task = asyncio.ensure_future(
        exec_mod._acquire_request_lock_and_slot(
            current_user=TEST_USER,
            stream=True,
            lock_conversation_id="conv-cancel-slot",
            lock_message_id="msg-cancel-slot",
            lock_ttl_sec=30,
            duplicate_detail="duplicate submit",
        )
    )
    await asyncio.wait_for(slot_taken.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert lease.released is True
    # The lock round trip was cancelled before it answered, so we never held it.
    release_lock_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelling_the_gather_releases_the_lock_the_slot_never_needed(monkeypatch):
    """The mirror case: the lock lands, then the disconnect cancels the gather."""
    release_lock_mock = AsyncMock(return_value=None)
    lock_taken = asyncio.Event()

    async def _lock(**kwargs):
        lock_taken.set()
        return await grant_request_lock(**kwargs)

    async def _slot(**_kwargs):
        await asyncio.Event().wait()  # never returns; cancelled below
        raise AssertionError("unreachable")

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    monkeypatch.setattr(exec_mod, "acquire_sse_slot_or_503", _slot)
    record_request_lock_releases(monkeypatch, release_lock_mock)

    task = asyncio.ensure_future(
        exec_mod._acquire_request_lock_and_slot(
            current_user=TEST_USER,
            stream=True,
            lock_conversation_id="conv-cancel-lock",
            lock_message_id="msg-cancel-lock",
            lock_ttl_sec=30,
            duplicate_detail="duplicate submit",
        )
    )
    await asyncio.wait_for(lock_taken.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    release_lock_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_slot_error_behind_a_duplicate_refusal_is_logged(monkeypatch, caplog):
    """The 409 wins, but the slot failure it hides must not vanish silently."""
    release_lock_mock = AsyncMock(return_value=None)

    async def _lock(**_kwargs):
        return None

    async def _slot(**_kwargs):
        raise HTTPException(status_code=503, detail="no slots")

    monkeypatch.setattr(exec_mod, "try_acquire_request_lock", _lock)
    monkeypatch.setattr(exec_mod, "acquire_sse_slot_or_503", _slot)
    record_request_lock_releases(monkeypatch, release_lock_mock)

    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as excinfo:
        await exec_mod._acquire_request_lock_and_slot(
            current_user=TEST_USER,
            stream=True,
            lock_conversation_id="conv-both-fail",
            lock_message_id="msg-both-fail",
            lock_ttl_sec=30,
            duplicate_detail="duplicate submit",
        )

    assert excinfo.value.status_code == 409
    assert "no slots" in caplog.text


@pytest.mark.asyncio
async def test_active_goal_read_runs_inside_the_preparation_gather(monkeypatch):
    """The goal read must overlap the gather, not queue up behind it.

    ``prepare_active_goal`` needs only the conversation row and
    its id, both already in hand before the gather starts, so running it after
    the gather added a full DB round trip to the serial part of the TTFT path.
    Here the seq reservation -- an ordinary gather member -- blocks until the
    goal read has started: serial ordering deadlocks it, concurrent ordering
    does not.
    """
    from app import agent_start_service as exec_mod

    fake_agent = _FakeAgent()
    _patch_common_chat_dependencies(monkeypatch, exec_mod, fake_agent=fake_agent)

    goal_started = asyncio.Event()
    waited = False

    async def _goal(*_args, **_kwargs):
        goal_started.set()
        return prep_mod.PreparedActiveGoal(snapshot=None, duration_ms=None)

    async def _user_profile():
        nonlocal waited
        waited = True
        await asyncio.wait_for(goal_started.wait(), timeout=2)

    monkeypatch.setattr(prep_mod, "prepare_active_goal", _goal)
    monkeypatch.setattr(prep_mod, "fetch_user_profile", _user_profile)

    response = await agent_chat_execution.start_agent_chat(
        _build_request(exec_mod, message="Summarize my tasks."),
        delivery=det_mod.agent_turn_http_response,
        id="AnyAgent",
        current_user=TEST_USER,
        credentials=None,
    )

    _assert_non_stream_response(response, conversation_id="conv-lock", message_id="msg-lock")
    assert goal_started.is_set()
    assert waited is True
