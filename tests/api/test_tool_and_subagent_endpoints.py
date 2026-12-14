import asyncio
from contextlib import asynccontextmanager
import types
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app import agent_lab_sessions, agent_prewarm, agent_start_service as execution_endpoints, sub_agent_start_service
from app.asgi import app
from app.endpoints import (
    chat_preparation as chat_preparation_endpoints,
    detached_stream as detached_stream_endpoints,
    direct_runs as direct_run_endpoints,
)
from app.endpoints.shared import set_agent_registry
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, get_current_principal, get_current_user
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.context.entity_resolvers import ContextRefResolution, ResolvedMention
from framework.database.base import ConversationData, ConversationOriginType, ConversationPartData
from framework.execution import request_preparation as request_preparation_module
from framework.execution.recording import ExecutionService
from framework.execution.request_lock import RequestLockUnavailable
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.knowledge.automatic_search import AutomaticKnowledgeSearch
from framework.llm.message_seq import SEQ_KEY
from framework.llm.reasoning import ReasoningConfig
from framework.memory.auto_recall import AutoRecallOutcome
from framework.memory.recall import MemoryRecallMatch
from framework.models.executable import Event, ExecutionContext, ExecutionMetrics
from framework.models.memory_policy import MemoryPolicy
from framework.services.prompt_config_service import PromptConfigReadTimeout
from framework.services.runtime_resource_catalog import RuntimeResourceCatalog
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.nonpersistent_agent import nonpersistent_agent_admission
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.request_lock import (
    TEST_LOCK_OWNER,
    grant_request_lock,
    record_request_lock_releases,
    request_lock_outcomes,
)
from tests.fixtures.root_turn import patch_root_turn_ownership
from tests.fixtures.settings import user_settings_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

# Mark all tests in this module as API tests
pytestmark = [pytest.mark.api]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}))


TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"
TEST_IMAGE_ATTACHMENT_ID = "22222222-2222-4222-8222-222222222222"


@asynccontextmanager
async def _noop_execution_guard(**_kwargs):
    yield


class InMemoryAgentRegistry:
    def __init__(self) -> None:
        self._agents: dict[str, Agent] = {}
        self._counter = 0

    def register(self, agent: Agent) -> str:
        self._counter += 1
        agent_id = f"test-agent-{self._counter}"
        self._agents[agent_id] = agent
        return agent_id

    async def get_agent_by_id(self, agent_id: str, _use_cache: bool = True) -> Agent | None:
        return self._agents.get(agent_id)

    async def invalidate_cache(self, agent_id: str | None = None, global_invalidation: bool = False) -> None:
        _ = (agent_id, global_invalidation)


_ROOT_ERROR_MESSAGE_TEXT = "**Error**: Agent run failed."


def record_persisted_error_messages(monkeypatch: pytest.MonkeyPatch, record: AsyncMock) -> None:
    """Report each persisted root error message to ``record`` instead of writing it.

    Endpoint failures persist "**Error**: Agent run failed." through the public
    execution service. Pair with a stubbed seq reservation so a stray write is
    recorded rather than failing silently on the storage-free stack.
    """

    async def record_text_segment(**kwargs: Any) -> None:
        if kwargs.get("content") == _ROOT_ERROR_MESSAGE_TEXT:
            await record(**kwargs)

    monkeypatch.setattr(ExecutionService, "record_agent_text_segment", record_text_segment)


def _conversation_stub(
    conversation_id: str,
    *,
    agent_id: str,
    origin_type: ConversationOriginType = "user_chat",
    metadata: dict[str, object] | None = None,
    access_level: str = "owner",
):
    return ConversationData(
        id=conversation_id,
        owner_user_id=canonical_test_user_id("auth0|test-user"),
        agent_id=agent_id,
        title=None,
        metadata=metadata if metadata is not None else {},
        replay_version=0,
        origin_type=origin_type,
        access_level=access_level,
        created_at=utc_now_naive(),
        updated_at=utc_now_naive(),
    )


def _runtime_scoped_principal(
    *,
    resource_decisions: list[dict[str, object]] | None = None,
    effective_config: dict[str, object] | None = None,
    effective_resource_bindings: list[dict[str, object]] | None = None,
    governed_resource_types: list[str] | None = None,
):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test-user"),
        email="test@example.com",
        tenant_name="test-tenant",
        runtime_provider="fabrikam",
        runtime_scope_path=(
            {"provider": "fabrikam", "scopeType": "product", "scopeId": "agentflow"},
            {"provider": "fabrikam", "scopeType": "account", "scopeId": "account-1"},
        ),
        runtime_effective_config=effective_config or {},
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": resource_decisions or [],
                "effectiveResourceBindings": effective_resource_bindings,
                "governedResourceTypes": governed_resource_types,
            }
        },
    )


def _runtime_denial(resource_type: str, resource_id: str) -> dict[str, object]:
    return {
        "version": "v1",
        "registered": True,
        "strategy": "enablement",
        "resource_type": resource_type,
        "resource_id": resource_id,
        "binding_action": "remove",
        "enabled": False,
        "scope_type": "account",
        "scope_id": "account-1",
    }


@pytest.fixture
def test_registry(app_dependency_overrides, monkeypatch):
    registry = InMemoryAgentRegistry()

    async def _mock_user():
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test-user"),
            email="test@example.com",
            tenant_name="test-tenant",
        )

    set_agent_registry(registry)
    app_dependency_overrides[get_current_user] = _mock_user
    app_dependency_overrides[get_current_principal] = _mock_user

    class _MockSettingsService:
        async def get_settings(self, user_id: str):  # noqa: ARG002
            return user_settings_fixture()

    async def _mock_get_settings_service():
        return _MockSettingsService()

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        _ = block_size
        return 0

    async def _mock_load_prompt_configs(_user_id: str):
        return {}

    async def _mock_fetch_user_profile():
        return None

    async def _mock_build_registered_prompt_blocks(*_args, **_kwargs):
        return {}, []

    async def _mock_load_db_prompt_blocks(*_args, **_kwargs):
        return []

    async def _mock_rebuild_llm_history_from_parts(
        _conversation_id: str,
        _parent_call_id: str | None = None,
        *_args,
        **_kwargs,
    ):
        return []

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        conversation_agent_id = "test-agent"
        if len(registry._agents) == 1:
            registered_agent_id, registered_agent = next(iter(registry._agents.items()))
            conversation_agent_id = getattr(registered_agent, "_db_agent_id", None) or registered_agent_id
        return _conversation_stub(conversation_id, agent_id=conversation_agent_id)

    async def _mock_get_conversation_part(_part_id: str):
        return None

    async def _mock_get_conversation_parts(_conversation_id: str, **_kwargs):
        return []

    async def _mock_list_runs(_conversation_id: str, **_kwargs):
        return []

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    monkeypatch.setattr(request_preparation_module, "get_settings_service", _mock_get_settings_service)
    monkeypatch.setattr("framework.tools.run_tool_catalog.ToolService.list_tools_by_names", AsyncMock(return_value=[]))
    monkeypatch.setattr(request_preparation_module, "load_prompt_configs", _mock_load_prompt_configs)
    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", _mock_load_prompt_configs)
    monkeypatch.setattr(chat_preparation_endpoints, "fetch_user_profile", _mock_fetch_user_profile)
    monkeypatch.setattr(
        chat_preparation_endpoints, "build_registered_prompt_blocks", _mock_build_registered_prompt_blocks
    )
    monkeypatch.setattr(chat_preparation_endpoints, "load_db_prompt_blocks", _mock_load_db_prompt_blocks)
    monkeypatch.setattr(chat_preparation_endpoints, "load_conversation_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr(
        chat_preparation_endpoints, "core_memory_withdrawal_revision", AsyncMock(return_value="fixture-withdrawal")
    )
    monkeypatch.setattr(agent_prewarm, "load_db_prompt_blocks", _mock_load_db_prompt_blocks)
    monkeypatch.setattr("framework.prompts.db_blocks.load_db_prompt_blocks", _mock_load_db_prompt_blocks)
    # Direct sub-agent runs bind the run's resource composition while preparing
    # prompt blocks; the in-memory sub-agents here carry fake DB ids and no
    # catalog, so they compose no skills or artifacts.
    monkeypatch.setattr(
        "framework.services.runtime_resource_catalog.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr("framework.agents.history_rebuilder.rebuild", _mock_rebuild_llm_history_from_parts)
    monkeypatch.setattr(
        "app.agent_chat_execution.prime_tenant_artifact_types_best_effort",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        chat_preparation_endpoints, "auto_recall_archival_memory", AsyncMock(return_value=AutoRecallOutcome(()))
    )
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "auto_recall_conversations",
        AsyncMock(return_value=AutoRecallOutcome(())),
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation_part", _mock_get_conversation_part)
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation_parts", _mock_get_conversation_parts)
    monkeypatch.setattr(execution_endpoints.ConversationService, "list_runs", _mock_list_runs)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )
    monkeypatch.setattr(
        execution_endpoints.agent_chat_runtime,
        "start_conversation_run",
        AsyncMock(return_value="run-api-test"),
    )
    monkeypatch.setattr(
        execution_endpoints.agent_chat_runtime,
        "settle_conversation_run",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", AsyncMock(return_value=None))
    patch_root_turn_ownership(monkeypatch, execution_endpoints, direct_mod=direct_run_endpoints)

    async def _reload_current_conversation(conversation_id: str, **_kwargs):
        return await execution_endpoints.ConversationService.get_conversation(conversation_id)

    monkeypatch.setattr(execution_endpoints, "reload_chat_conversation_for_turn", _reload_current_conversation)
    monkeypatch.setattr(sub_agent_start_service, "reload_chat_conversation_for_turn", _reload_current_conversation)
    monkeypatch.setattr(direct_run_endpoints.ExecutionService, "start_execution_part", AsyncMock(return_value=None))
    monkeypatch.setattr(direct_run_endpoints, "enqueue_outbox", AsyncMock(return_value="outbox_row"))
    monkeypatch.setattr(direct_run_endpoints, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        sub_agent_start_service,
        "prepare_prompt_guardrails",
        AsyncMock(return_value=GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(
        "app.agent_chat_execution.prepare_prompt_guardrails",
        AsyncMock(return_value=GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(direct_run_endpoints, "execution_guard", _noop_execution_guard)
    monkeypatch.setattr(sub_agent_start_service, "execution_start_guard", _noop_execution_guard)
    monkeypatch.setattr(direct_run_endpoints, "require_active_agent_tools", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sub_agent_start_service,
        "require_active_sub_agent_relationships",
        AsyncMock(return_value=None),
    )
    try:
        with nonpersistent_agent_admission():
            yield registry
    finally:
        set_agent_registry(None)


class MinimalSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="Mini", description="Minimal")

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class InputCapturingSubAgent(SubAgent):
    captured_input: Any | None = None
    captured_request_context: RuntimeContext | None = None
    captured_kwargs: dict[str, object] = {}
    captured_context_history: list[dict[str, object]] = []

    def __init__(self):
        super().__init__(name="MemoryMini", description="Capture enriched input")

    async def _do(self, _input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        InputCapturingSubAgent.captured_input = _input
        request_context = kwargs.get("request_context")
        InputCapturingSubAgent.captured_request_context = (
            request_context if isinstance(request_context, RuntimeContext) else None
        )
        InputCapturingSubAgent.captured_kwargs = kwargs
        InputCapturingSubAgent.captured_context_history = context.conversation_history
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class SeqCapturingSubAgent(SubAgent):
    seen_initial_seq: int | None = None

    def __init__(self):
        super().__init__(name="SeqMini", description="Capture initial seq")

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        SeqCapturingSubAgent.seen_initial_seq = context.initial_seq
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class OverrideCapturingSubAgent(SubAgent):
    captured_kwargs: dict[str, object] = {}
    captured_persist_trace_phases: bool | None = None
    captured_tool_overrides: dict[str, object | None] = {}

    def __init__(self):
        super().__init__(name="OverrideMini", description="Capture forwarded overrides")

    async def execute_as_tool(self, *args, voice=None, style=None, verbosity=None, **kwargs):  # type: ignore[override]
        OverrideCapturingSubAgent.captured_tool_overrides = {
            "voice": voice,
            "style": style,
            "verbosity": verbosity,
        }
        async for event in super().execute_as_tool(*args, voice=voice, style=style, verbosity=verbosity, **kwargs):
            yield event

    async def _do(self, _input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        OverrideCapturingSubAgent.captured_kwargs = kwargs
        OverrideCapturingSubAgent.captured_persist_trace_phases = context.persist_trace_phases
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class NameOnlySalesforceSubAgent(SubAgent):
    captured_request_context: RuntimeContext | None = None

    def __init__(self):
        super().__init__(name="RecordsAgent", description="Name-only Salesforce-like sub-agent")

    async def _do(self, _input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        request_context = kwargs.get("request_context")
        if isinstance(request_context, RuntimeContext):
            NameOnlySalesforceSubAgent.captured_request_context = request_context
        else:
            NameOnlySalesforceSubAgent.captured_request_context = None
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


@pytest.mark.asyncio
async def test_subagent_run_aggregated_events(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="test")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    user_parts: list[dict[str, object]] = []

    async def _mock_create_conversation(*_args, **kwargs):
        return _conversation_stub(
            "conv_subagent01",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "create_conversation",
        _mock_create_conversation,
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "add_user_message_part",
        _mock_add_user_message_part,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hi",
            "message_id": "m1",
            "stream": False,
            "verbose": True,
            "debug": True,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "events" in data and isinstance(data["events"], list)
        # Runtime call_id is server-generated; events for this run share the
        # same server-side call_id rather than echoing a client-supplied one.
        root_start = next(e for e in data["events"] if e.get("type") == "start" and not e.get("parent_call_id"))
        runtime_call_id = root_start.get("call_id")
        assert isinstance(runtime_call_id, str) and runtime_call_id.startswith("subagent_")
        # Should include an END event for the wrapper
        end_events = [e for e in data["events"] if e.get("type") == "end" and e.get("call_id") == runtime_call_id]
        assert end_events, "expected at least one end event"
        root_lifecycle_events = [
            e
            for e in data["events"]
            if e.get("type") != "delta" and e.get("metadata", {}).get("trace_phase") is not True
        ]
        non_root_lifecycle_events = [e for e in root_lifecycle_events if e.get("call_id") != runtime_call_id]
        assert not non_root_lifecycle_events, non_root_lifecycle_events
        trace_phase_events = [e for e in data["events"] if e.get("metadata", {}).get("trace_phase") is True]
        assert trace_phase_events
        phase_call_ids = {e.get("call_id") for e in trace_phase_events}
        assert all(
            e.get("parent_call_id") == runtime_call_id or e.get("parent_call_id") in phase_call_ids
            for e in trace_phase_events
        )
        assert len(user_parts) == 1
        assert user_parts[0]["conversation_id"] == "conv_subagent01"
        assert user_parts[0]["part_id"] == "m1"
    assert user_parts[0]["content"] == "hi"


@pytest.mark.asyncio
async def test_subagent_run_direct_auto_memory_policy_injects_archival_memory(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent memory policy")
    sub = InputCapturingSubAgent()
    sub.config.retrieval_mode = "tool_calls"
    sub._db_agent_id = "db-sub-agent-memory"
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    recall_archival_mock = AsyncMock(
        return_value=AutoRecallOutcome(
            (
                MemoryRecallMatch(
                    id="memory-acme",
                    content="Acme renewal deadline is May 12.",
                    score=0.9,
                    scope="user",
                    agent_id=None,
                    kind="archival",
                    updated_at="2026-07-01T00:00:00",
                    source_conversation_id="conv-source",
                ),
            )
        )
    )
    user_parts: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id="db-sub-agent-memory")

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 5

    monkeypatch.setattr(chat_preparation_endpoints, "auto_recall_archival_memory", recall_archival_mock)
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "auto_recall_conversations",
        AsyncMock(return_value=AutoRecallOutcome(())),
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)

    async def capture_admitted_enrichment(**kwargs):
        assert len(user_parts) == 1
        user_parts[0]["enrichment_data"] = kwargs["enrichment_data"]
        user_parts[0]["turn_input"] = kwargs["turn_input"]

    monkeypatch.setattr(
        execution_endpoints.ConversationService, "complete_admitted_user_message", capture_admitted_enrichment
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )

    InputCapturingSubAgent.captured_input = None
    InputCapturingSubAgent.captured_request_context = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "What should I do about Acme?",
            "conversation_id": "c_direct_memory",
            "message_id": "m_direct_memory",
            "stream": False,
            "memory_policy": {
                "archival_auto_recall": True,
                "archival_limit": 3,
                "min_score": 0.25,
            },
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/MemoryMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    # PR #540 routes archival recall through the user reminder pipeline
    # rather than splicing it into the message body, so the sub-agent sees the
    # bare user message and the reminder block lands in the request context.
    assert InputCapturingSubAgent.captured_input == "What should I do about Acme?"
    assert InputCapturingSubAgent.captured_request_context is not None
    assert InputCapturingSubAgent.captured_request_context.agent_invocation_mode is AgentInvocationMode.DIRECT
    assert InputCapturingSubAgent.captured_request_context.memory_policy.archival_auto_recall is True
    assert InputCapturingSubAgent.captured_request_context.archival_recall_items == [
        {
            "id": "memory-acme",
            "content": "Acme renewal deadline is May 12.",
            "source_conversation_id": "conv-source",
            "scope": "user",
            "agent_id": None,
        }
    ]
    reminder_blocks = InputCapturingSubAgent.captured_request_context.user_prompt_reminder_blocks
    assert any(
        "<archival_memory>" in block and "Acme renewal deadline is May 12." in block for block in reminder_blocks
    )
    recall_archival_mock.assert_awaited_once()
    recall_kwargs = recall_archival_mock.await_args.kwargs
    assert recall_kwargs["user_id"] == canonical_test_user_id("auth0|test-user")
    assert recall_kwargs["message"] == "What should I do about Acme?"
    assert recall_kwargs["agent_id"] == "db-sub-agent-memory"
    assert recall_kwargs["timeout_sec"] == chat_preparation_endpoints._GATHER_TIMEOUT_ARCHIVAL_RECALL
    assert recall_kwargs["label"] == "direct_sub_agent archival_recall"
    assert recall_kwargs["memory_policy"].archival_auto_recall is True
    assert recall_kwargs["memory_policy"].archival_limit == 3
    assert recall_kwargs["memory_policy"].min_score == 0.25
    assert len(user_parts) == 1
    assert user_parts[0]["content"] == "What should I do about Acme?"
    assert user_parts[0]["enrichment_data"] == {
        "automated": False,
        "regenerated": False,
        "archival_recall": {
            "owner_user_id": canonical_test_user_id("auth0|test-user"),
            "count": 1,
            "memories": [
                {
                    "id": "memory-acme",
                    "content": "Acme renewal deadline is May 12.",
                    "source_conversation_id": "conv-source",
                }
            ],
        },
    }
    # The persisted replay keeps the bare message but does not carry the
    # current-turn archival reminder into future history rebuilds.
    persisted_turn_input = user_parts[0]["turn_input"]["content"]
    assert "What should I do about Acme?" in persisted_turn_input
    assert "<system_reminders>" not in persisted_turn_input
    assert "<archival_memory>" not in persisted_turn_input
    assert "Acme renewal deadline is May 12." not in persisted_turn_input


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_subagent_run_direct_enriches_context_and_uses_preloaded_history(
    test_registry,
    monkeypatch,
    automatic,
):
    master = Agent(name="MainAgent", description="direct sub-agent context parity")
    sub = InputCapturingSubAgent()
    sub.config.retrieval_mode = "both" if automatic else "tool_calls"
    from tools.internal.retrieval import retrieval

    sub.register_tool(retrieval.get())
    sub._db_agent_id = "db-sub-agent-context"
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    user_parts: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id="db-sub-agent-context")

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_rebuild_llm_history_from_parts(
        conversation_id: str,
        parent_call_id: str | None = None,
        *_args,
        **_kwargs,
    ):
        assert conversation_id == "c_direct_context"
        assert parent_call_id is None
        return [{"role": "user", "content": "previous turn", SEQ_KEY: 7}]

    attachment_payload = [
        {
            "metadata": {
                "file_id": TEST_ATTACHMENT_ID,
                "original_name": "brief.txt",
                "file_type": "text/plain",
                "processing_status": "ready",
                "processing_error": None,
                "content_preview_truncated": False,
            },
            "content": {"text": "Attachment body", "summary": ""},
        }
    ]
    entity_payload = [
        ResolvedMention(
            system="crm", type="account", ref_id="acct-1", id="acct-1", name="Acme", content="CRM context body"
        )
    ]
    kb_payload = {
        "total_results": 1,
        "results": [
            {
                "kb_id": "kb-1",
                "kb_name": "Sales KB",
                "chunk": {
                    "id": "chunk-1",
                    "source_file": "kb.txt",
                    "chunk_index": 0,
                    "content": "Knowledge base body",
                    "metadata": {"file_name": "kb.txt"},
                },
            }
        ],
        "search_metadata": {},
    }

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)

    async def capture_admitted_enrichment(**kwargs):
        assert len(user_parts) == 1
        user_parts[0]["enrichment_data"] = kwargs["enrichment_data"]
        user_parts[0]["turn_input"] = kwargs["turn_input"]

    monkeypatch.setattr(
        execution_endpoints.ConversationService, "complete_admitted_user_message", capture_admitted_enrichment
    )
    monkeypatch.setattr("framework.agents.history_rebuilder.rebuild", _mock_rebuild_llm_history_from_parts)
    monkeypatch.setattr(
        sub_agent_start_service,
        "resolve_requested_agent_knowledge_base_scope",
        AsyncMock(return_value=["kb-1"]),
    )
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "gather_authorized_attachment_contents",
        AsyncMock(return_value=attachment_payload),
    )
    monkeypatch.setattr(chat_preparation_endpoints, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "resolve_entities",
        AsyncMock(return_value=ContextRefResolution(entities=entity_payload, unavailable=[])),
    )
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "automatic_knowledge_search",
        AsyncMock(return_value=AutomaticKnowledgeSearch(kb_payload, ())),
    )

    InputCapturingSubAgent.captured_input = None
    InputCapturingSubAgent.captured_request_context = None
    InputCapturingSubAgent.captured_kwargs = {}
    InputCapturingSubAgent.captured_context_history = []
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "Summarize this",
            "conversation_id": "c_direct_context",
            "message_id": "m_direct_context",
            "stream": False,
            "verbose": True,
            "attachment_ids": [TEST_ATTACHMENT_ID],
            "context_refs": [{"ref_system": "crm", "ref_type": "account", "ref_id": "acct-1"}],
            "knowledge_bases": ["kb-1"],
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/MemoryMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert InputCapturingSubAgent.captured_input is not None
    assert "Summarize this" in InputCapturingSubAgent.captured_input
    assert "<resolved_mention" in InputCapturingSubAgent.captured_input
    assert ("<retrieved_knowledge" in InputCapturingSubAgent.captured_input) is automatic
    assert "<attached_document" in InputCapturingSubAgent.captured_input
    assert "CRM context body" in InputCapturingSubAgent.captured_input
    assert ("Knowledge base body" in InputCapturingSubAgent.captured_input) is automatic
    assert "Attachment body" in InputCapturingSubAgent.captured_input

    # Seq rides on the history dict under ``_seq``; there is no separate map.
    assert InputCapturingSubAgent.captured_context_history == [{"role": "user", "content": "previous turn", SEQ_KEY: 7}]
    assert "conversation_history_seq_map" not in InputCapturingSubAgent.captured_kwargs
    assert InputCapturingSubAgent.captured_kwargs["history_preloaded"] is True

    assert len(user_parts) == 1
    assert user_parts[0]["content"] == "Summarize this"
    assert user_parts[0]["enrichment_data"] == {
        "automated": False,
        "regenerated": False,
        "attachments": [{"file_id": TEST_ATTACHMENT_ID, "filename": "brief.txt", "file_type": "text/plain"}],
        "entities": [{"system": "crm", "type": "account", "id": "acct-1", "name": "Acme"}],
        **({"kb_results": {"kb_ids": ["kb-1"], "total": 1, "included": 1}} if automatic else {}),
    }
    persisted_turn_input = user_parts[0]["turn_input"]["content"]
    assert "<resolved_mention" in persisted_turn_input
    assert ("<retrieved_knowledge" in persisted_turn_input) is automatic
    assert "<attached_document" in persisted_turn_input


@pytest.mark.asyncio
async def test_subagent_run_direct_image_attachment_overrides_text_only_model(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent image model parity")
    sub = InputCapturingSubAgent()
    sub.config.retrieval_mode = "tool_calls"
    sub._db_agent_id = "db-sub-agent-image"
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    user_parts: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id="db-sub-agent-image")

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    image_payload = [
        {
            "metadata": {
                "file_id": TEST_IMAGE_ATTACHMENT_ID,
                "original_name": "chart.png",
                "file_type": ".PNG",
                "url": "https://example.com/chart.png",
                "processing_status": "ready",
                "processing_error": None,
                "content_preview_truncated": False,
            },
            "content": {"text": "Chart OCR fallback", "summary": ""},
        }
    ]

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "gather_authorized_attachment_contents",
        AsyncMock(return_value=image_payload),
    )

    InputCapturingSubAgent.captured_input = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/MemoryMini/run",
            json={
                "message": "What is in this chart?",
                "conversation_id": "c_direct_image",
                "message_id": "m_direct_image",
                "stream": False,
                "attachment_ids": [TEST_IMAGE_ATTACHMENT_ID],
                "model": "xai/grok-4.3",
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert isinstance(InputCapturingSubAgent.captured_input, list)
    assert InputCapturingSubAgent.captured_input[0]["type"] == "text"
    image_ref = {
        "type": "attachment_image",
        "file_id": TEST_IMAGE_ATTACHMENT_ID,
        "filename": "chart.png",
        "detail": "auto",
    }
    assert InputCapturingSubAgent.captured_input[1:] == [image_ref]
    assert len(user_parts) == 1
    turn_input = user_parts[0]["turn_input"]
    assert turn_input["kind"] == "parts"
    assert turn_input["content"][1:] == [image_ref]
    persisted_text = turn_input["content"][0]["text"]
    assert "What is in this chart?" in persisted_text
    assert f'id="{TEST_IMAGE_ATTACHMENT_ID}"' in persisted_text
    assert 'file="chart.png"' in persisted_text
    assert "Chart OCR fallback" not in persisted_text
    assert "view_file(source=<this attachment UUID>)" in persisted_text


@pytest.mark.asyncio
async def test_subagent_run_direct_accepts_regenerate_marker(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent regenerate guard")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    captured_regenerate_target: list[str | None] = []

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=sub._db_agent_id or "Mini")

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_prepare_agent_chat_run(**kwargs):
        request = kwargs["request"]
        captured_regenerate_target.append(request.regenerate_after_user_part_id)
        return chat_preparation_endpoints.ChatRunPreparation(
            agent_input=request.message,
            capability_query=request.message,
            request_context=RuntimeContext(memory_enabled=True),
            conversation_history=[],
            should_auto_title=False,
            schedule_memory=False,
            initial_seq=12,
            seq_block_end=12 + 65535,
            user_seq=11,
        )

    regenerate_target = ConversationPartData(
        id="part-user-1",
        conversation_id="c_direct_regen",
        part_type="user",
        seq=11,
        content="Original request",
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "get_conversation_part",
        AsyncMock(side_effect=lambda part_id: regenerate_target if part_id == regenerate_target.id else None),
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(sub_agent_start_service, "prepare_agent_chat_run", _mock_prepare_agent_chat_run)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
            json={
                "message": "redo that",
                "conversation_id": "c_direct_regen",
                "message_id": "m_direct_regen",
                "regenerate_after_user_part_id": "part-user-1",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert captured_regenerate_target == ["part-user-1"]


@pytest.mark.asyncio
async def test_subagent_run_direct_creates_conversation_and_offsets_initial_seq(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent create conversation path")
    sub = SeqCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    created_conversations: list[dict[str, object]] = []
    user_parts: list[dict[str, object]] = []
    access_checks: list[tuple[str, str]] = []

    async def _mock_create_conversation(**kwargs):
        created_conversations.append(kwargs)
        return _conversation_stub(
            "conv_subagent01",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    async def _mock_require_conversation_access(conversation_id: str, user_id: str, **_kwargs):
        access_checks.append((conversation_id, user_id))
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 17

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )

    SeqCapturingSubAgent.seen_initial_seq = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # No conversation_id in the request — the server generates one via
        # ``create_conversation``; the response surfaces the new handle.
        payload = {
            "message": "hi",
            "message_id": "m_direct_create",
            "stream": False,
            "verbose": True,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/SeqMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))

    assert len(created_conversations) == 1
    metadata = created_conversations[0].get("metadata")
    assert isinstance(metadata, dict)
    assert metadata.get("direct_sub_agent") is True
    assert metadata.get("sub_agent_id") == "SeqMini"

    assert access_checks == []

    assert len(user_parts) == 1
    assert user_parts[0]["conversation_id"] == "conv_subagent01"
    assert user_parts[0]["part_id"] == "m_direct_create"
    assert user_parts[0]["content"] == "hi"
    assert user_parts[0]["seq"] == 17

    assert SeqCapturingSubAgent.seen_initial_seq == 18


@pytest.mark.asyncio
async def test_subagent_run_direct_persists_conversation_under_sub_agent_id(test_registry, monkeypatch):
    """Direct sub-agent runs create a conversation owned by the sub-agent.

    Per the per-agent scoping invariant: a conversation persisted by the
    direct sub-agent endpoint must be readable by the sub-agent's own
    auto-recall + ``search_past_conversations`` + ``read_conversation``
    (which all key on ``conversations.agent_id == sub_agent._db_agent_id``)
    and must NOT be readable by the parent agent or by sibling sub-agents
    sharing the same parent.
    """
    master = Agent(name="MainAgent", description="direct sub-agent ownership")
    master._db_agent_id = "db-parent-main"
    sub = SeqCapturingSubAgent()
    sub.config.retrieval_mode = "tool_calls"
    sub._db_agent_id = "db-sub-seqmini"
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    created_conversations: list[dict[str, object]] = []

    async def _mock_create_conversation(**kwargs):
        created_conversations.append(kwargs)
        return _conversation_stub(
            "conv_subagent_f1",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    async def _mock_add_user_message_part(**_kwargs):
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 1

    # Capture the (user_id, agent_id) the recall paths see — the sub-agent's
    # own conversation auto-recall must look under the sub-agent's id, never
    # under the parent's.
    recall_archival_calls: list[dict[str, object]] = []
    recall_conversation_calls: list[dict[str, object]] = []

    async def _capture_archival_recall(**kwargs):
        recall_archival_calls.append(kwargs)
        return AutoRecallOutcome(())

    async def _capture_conversation_recall(**kwargs):
        recall_conversation_calls.append(kwargs)
        return AutoRecallOutcome(())

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )
    monkeypatch.setattr(chat_preparation_endpoints, "auto_recall_archival_memory", _capture_archival_recall)
    monkeypatch.setattr(chat_preparation_endpoints, "auto_recall_conversations", _capture_conversation_recall)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "remember Acme",
            "message_id": "m_f1_direct",
            "stream": False,
            "verbose": True,
            "memory_policy": {"archival_auto_recall": True, "conversation_auto_recall": True},
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/SeqMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200

    # The new conversation row is owned by the sub-agent. The parent's id
    # MUST NOT appear in ``agent_id`` — otherwise the sub-agent cannot recall
    # this conversation on later turns and the parent would accidentally
    # surface it.

    assert len(created_conversations) == 1
    create_kwargs = created_conversations[0]
    assert create_kwargs["agent_id"] == "db-sub-seqmini"
    assert create_kwargs["agent_id"] != "db-parent-main"
    assert create_kwargs["agent_id"] != agent_id  # URL path id, also wrong
    metadata = create_kwargs.get("metadata")
    assert isinstance(metadata, dict)
    assert metadata.get("direct_sub_agent") is True
    assert metadata.get("sub_agent_id") == "SeqMini"

    # Per-agent recall scoping: the sub-agent endpoint's gather block keys
    # both recall paths on the sub-agent's id so subsequent turns can see
    # this conversation. Parent-scoped recall (same user, parent's id) would
    # return nothing — verified indirectly via the asserted scope below.
    assert len(recall_conversation_calls) == 1
    assert recall_conversation_calls[0]["agent_id"] == "db-sub-seqmini"
    assert len(recall_archival_calls) == 1
    assert recall_archival_calls[0]["agent_id"] == "db-sub-seqmini"


@pytest.mark.asyncio
async def test_subagent_run_direct_existing_conversation_checks_access_and_offsets_initial_seq(
    test_registry, monkeypatch
):
    master = Agent(name="MainAgent", description="direct sub-agent existing conversation path")
    sub = SeqCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    user_parts: list[dict[str, object]] = []
    conversation_lookups: list[tuple[str, str | None]] = []
    create_conversation_mock = AsyncMock(return_value=None)

    async def _mock_get_conversation(conversation_id: str, **kwargs):
        conversation_lookups.append((conversation_id, kwargs.get("user_id")))
        return _conversation_stub(conversation_id, agent_id="SeqMini")

    async def _mock_require_conversation_access(conversation_id: str, user_id: str, **_kwargs):
        raise AssertionError(f"unexpected duplicate access lookup for {conversation_id}/{user_id}")
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 88

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "create_conversation",
        create_conversation_mock,
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )

    SeqCapturingSubAgent.seen_initial_seq = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hello again",
            "conversation_id": "c_direct_existing",
            "message_id": "m_direct_existing",
            "stream": False,
            "verbose": True,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/SeqMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))

    create_conversation_mock.assert_not_called()
    assert conversation_lookups == [
        ("c_direct_existing", canonical_test_user_id("auth0|test-user")),
        ("c_direct_existing", None),  # private reload after the authenticated access check and lease
    ]

    assert len(user_parts) == 1
    assert user_parts[0]["conversation_id"] == "c_direct_existing"
    assert user_parts[0]["part_id"] == "m_direct_existing"
    assert user_parts[0]["content"] == "hello again"
    assert user_parts[0]["seq"] == 88

    assert SeqCapturingSubAgent.seen_initial_seq == 89


@pytest.mark.asyncio
async def test_subagent_run_direct_rejects_existing_conversation_for_different_agent(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent owner guard")
    sub = SeqCapturingSubAgent()
    sub._db_agent_id = "db-sub-seqmini-owner"
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    add_user_message_part = AsyncMock(return_value=None)
    reserve_conversation_part_seq_block = AsyncMock(return_value=88)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return types.SimpleNamespace(
            id=conversation_id,
            agent_id="db-other-agent",
            metadata={},
            replay_version=0,
            source=None,
            access_level="owner",
        )

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        reserve_conversation_part_seq_block,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/SeqMini/run",
            json={
                "message": "hello wrong thread",
                "conversation_id": "c_wrong_owner",
                "message_id": "m_wrong_owner",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    assert resp.json()["detail"]["error_code"] == "conversation_agent_mismatch"
    assert resp.json()["detail"]["message"] == "Conversation c_wrong_owner belongs to agent db-other-agent"
    assert resp.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"
    reserve_conversation_part_seq_block.assert_not_awaited()
    add_user_message_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_run_direct_handles_conversation_create_race(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent race-safe conversation create")
    sub = SeqCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    """Origin-based dedup race: two concurrent requests with the same
    ``(owner_user_id, origin_type, origin_id)`` both miss the lookup, the loser catches
    the unique-index ``IntegrityError`` and falls back to the winning row.
    """
    get_or_create_calls = {"count": 0}
    user_parts: list[dict[str, object]] = []

    async def _mock_get_or_create(**kwargs):
        get_or_create_calls["count"] += 1
        # Simulates the loser of the race: the service caught IntegrityError
        # and re-read the partial unique index, returning the winning row.
        return (
            _conversation_stub("conv_winner123", agent_id=kwargs["agent_id"], origin_type=kwargs.get("origin_type")),
            False,
        )

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 42

    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "get_or_create_conversation_by_origin",
        _mock_get_or_create,
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "find_conversation_by_origin",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )

    SeqCapturingSubAgent.seen_initial_seq = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hello",
            "message_id": "m_direct_race",
            "stream": False,
            "verbose": False,
            "origin_type": "system_chat",
            "origin_id": "2026-05-12",
            "origin_metadata": {"surface": "day_at_a_glance"},
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/SeqMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))

    assert get_or_create_calls["count"] == 1
    assert len(user_parts) == 1
    assert user_parts[0]["seq"] == 42
    assert user_parts[0]["conversation_id"] == "conv_winner123"
    assert SeqCapturingSubAgent.seen_initial_seq == 43


@pytest.mark.asyncio
async def test_subagent_run_direct_finalizes_conversation_run_on_cancellation(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent cancellation")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id="Mini")

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**_kwargs):
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 10

    start_run = AsyncMock(return_value="run-sub-cancel")
    finish_run = AsyncMock(return_value=None)
    release_lock = AsyncMock(return_value=None)
    persist_error = AsyncMock(return_value=None)

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", AsyncMock(side_effect=grant_request_lock))
    record_request_lock_releases(monkeypatch, release_lock)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "settle_conversation_run", finish_run)
    record_persisted_error_messages(monkeypatch, persist_error)
    monkeypatch.setattr(
        execution_endpoints,
        "collect_events_to_json",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )

    transport = ASGITransport(app=app)
    with pytest.raises(asyncio.CancelledError):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            await ac.post(
                f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
                json={
                    "message": "cancel me",
                    "conversation_id": "c_sub_cancel",
                    "message_id": "m_sub_cancel",
                    "stream": False,
                },
                headers={"Authorization": "Bearer test-token"},
            )

    finish_run.assert_awaited_once_with(
        run_id="run-sub-cancel",
        status="cancelled",
        error_info=None,
    )
    # Existing conversation → the turn-serialization guard acquires the
    # conversation-turn lock (released after run creation) in addition to the
    # per-turn lock (released in cleanup).
    release_lock.assert_any_await("test-tenant", "c_sub_cancel", "m_sub_cancel", owner_token=TEST_LOCK_OWNER)
    release_lock.assert_any_await(
        "test-tenant", "c_sub_cancel", execution_endpoints.CONVERSATION_TURN_LOCK_MESSAGE, owner_token=TEST_LOCK_OWNER
    )
    persist_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_run_stream_response_failure_does_not_schedule_detached_consumer(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent stream response failure")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    master.register_sub_agent_id(sub.id)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    start_run = AsyncMock(return_value="run-sub-stream-fail")
    finish_run = AsyncMock(return_value=None)
    fire_and_forget = Mock()
    sse_lease = Mock()
    persist_error = AsyncMock(return_value=None)

    def _raise_create_sse_response(_event_generator, **_kwargs):
        raise RuntimeError("sse construction failed")

    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "get_conversation",
        AsyncMock(side_effect=lambda conversation_id, **_kwargs: _conversation_stub(conversation_id, agent_id="Mini")),
    )
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_conversation_part_seq_block", AsyncMock(return_value=1)
    )
    record_persisted_error_messages(monkeypatch, persist_error)
    monkeypatch.setattr(
        chat_preparation_endpoints, "reserve_seq_and_persist_user_message", AsyncMock(return_value=(10, None))
    )
    monkeypatch.setattr(detached_stream_endpoints, "fire_and_forget", fire_and_forget)
    monkeypatch.setattr(detached_stream_endpoints, "create_sse_response", _raise_create_sse_response)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
            json={
                "message": "stream please",
                "conversation_id": "c_sub_stream_fail",
                "message_id": "m_sub_stream_fail",
                "stream": True,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 500
    fire_and_forget.assert_not_called()
    sse_lease.release.assert_called_once_with()
    finish_run.assert_awaited_once_with(
        run_id="run-sub-stream-fail",
        status="failed",
        error_info={
            "error_type": "RuntimeError",
            "error_message": "We couldn't complete your request. Please try again.",
            "error_source": "agentflow",
            "error_category": "internal_error",
            "retryable": True,
            "request_id": ANY,
        },
    )
    assert resp.json()["detail"] == "Internal error"
    # This storage-mocked profile never binds a real writer; it must not issue generated text.
    # Owned error persistence is protected by the real pre-handoff integration flow.
    persist_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_run_stream_requires_conversation_run_before_handoff(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent run tracking")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    master.register_sub_agent_id(sub.id)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    start_run = AsyncMock(return_value=None)
    sse_lease = Mock()
    start_detached = AsyncMock(return_value=None)
    persist_error = AsyncMock(return_value=None)
    release_lock_mock = AsyncMock(return_value=None)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", AsyncMock(side_effect=grant_request_lock))
    record_request_lock_releases(monkeypatch, release_lock_mock)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "get_conversation",
        AsyncMock(side_effect=lambda conversation_id, **_kwargs: _conversation_stub(conversation_id, agent_id="Mini")),
    )
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)
    monkeypatch.setattr(execution_endpoints, "start_detached_agent_events", start_detached)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_conversation_part_seq_block", AsyncMock(return_value=1)
    )
    record_persisted_error_messages(monkeypatch, persist_error)
    monkeypatch.setattr(
        chat_preparation_endpoints, "reserve_seq_and_persist_user_message", AsyncMock(return_value=(10, None))
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
            json={
                "message": "stream please",
                "conversation_id": "c_sub_run_required",
                "message_id": "m_sub_run_required",
                "stream": True,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Persisted direct execution requires its durable run"
    start_run.assert_awaited_once()
    start_detached.assert_not_awaited()
    sse_lease.release.assert_called_once_with()
    # Existing conversation → the turn-serialization guard runs and acquires the
    # conversation-turn lock, so cleanup releases BOTH it and the per-turn lock.
    release_lock_mock.assert_any_await(
        "test-tenant",
        "c_sub_run_required",
        "m_sub_run_required",
        owner_token=TEST_LOCK_OWNER,
    )
    release_lock_mock.assert_any_await(
        "test-tenant",
        "c_sub_run_required",
        execution_endpoints.CONVERSATION_TURN_LOCK_MESSAGE,
        owner_token=TEST_LOCK_OWNER,
    )
    persist_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_run_streaming_rejects_capacity_before_persisting(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent stream capacity")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    master.register_sub_agent_id(sub.id)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    reserve_and_persist = AsyncMock(return_value=(10, None))
    start_run = AsyncMock(return_value="run-sub-capacity")
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_preparation_endpoints, "reserve_seq_and_persist_user_message", reserve_and_persist)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
            json={
                "message": "stream please",
                "conversation_id": "c_sub_capacity",
                "message_id": "m_sub_capacity",
                "stream": True,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 503
    reserve_and_persist.assert_not_awaited()
    start_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_run_direct_skips_main_reasoning_default_and_forwards_override(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent forwards llm overrides")
    sub = OverrideCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id="OverrideMini")

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**_kwargs):
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 11

    class _MockSettingsService:
        async def get_settings(self, user_id: str):  # noqa: ARG002
            return user_settings_fixture()

    async def _mock_get_settings_service():
        return _MockSettingsService()

    monkeypatch.setattr(request_preparation_module, "get_settings_service", _mock_get_settings_service)
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )

    OverrideCapturingSubAgent.captured_kwargs = {}
    OverrideCapturingSubAgent.captured_tool_overrides = {}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        default_resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/OverrideMini/run",
            json={
                "message": "hi",
                "conversation_id": "c_override_default",
                "message_id": "m_override_default",
                "stream": False,
                "verbose": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )
        assert default_resp.status_code == 200
        assert OverrideCapturingSubAgent.captured_kwargs.get("reasoning") is None

        OverrideCapturingSubAgent.captured_kwargs = {}
        OverrideCapturingSubAgent.captured_tool_overrides = {}
        payload = {
            "message": "hi",
            "conversation_id": "c_override_forward",
            "message_id": "m_override_forward",
            "stream": False,
            "verbose": False,
            "max_tokens": 321,
            "top_p": 0.55,
            "frequency_penalty": 0.1,
            "presence_penalty": -0.2,
            "reasoning": {"mode": "effort", "effort": "medium"},
            "voice": "friendly",
            "style": "balanced",
            "verbosity": "low",
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/OverrideMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert OverrideCapturingSubAgent.captured_kwargs.get("max_tokens") == 321
    assert OverrideCapturingSubAgent.captured_kwargs.get("top_p") == 0.55
    assert OverrideCapturingSubAgent.captured_kwargs.get("frequency_penalty") == 0.1
    assert OverrideCapturingSubAgent.captured_kwargs.get("presence_penalty") == -0.2
    assert OverrideCapturingSubAgent.captured_kwargs.get("reasoning") == ReasoningConfig(mode="effort", effort="medium")
    assert OverrideCapturingSubAgent.captured_kwargs.get("verbosity") == "low"
    assert OverrideCapturingSubAgent.captured_tool_overrides == {
        "voice": "friendly",
        "style": "balanced",
        "verbosity": "low",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_debug", "expected_persist"),
    [(False, False), (True, True)],
)
async def test_subagent_run_direct_persists_trace_phases_only_when_debug(
    test_registry, monkeypatch, request_debug, expected_persist
):
    master = Agent(name="MainAgent", description="direct sub-agent trace persistence")
    sub = OverrideCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(
            conversation_id,
            agent_id="OverrideMini",
            origin_type="direct_sub_agent_chat",
        )

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**_kwargs):
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 31

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )

    OverrideCapturingSubAgent.captured_kwargs = {}
    OverrideCapturingSubAgent.captured_persist_trace_phases = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/OverrideMini/run",
            json={
                "message": "hi",
                "conversation_id": "conv_lane_direct",
                "message_id": "m_lane_direct",
                "stream": False,
                "verbose": False,
                "debug": request_debug,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert OverrideCapturingSubAgent.captured_persist_trace_phases is expected_persist
    assert "persist_trace_phases" not in OverrideCapturingSubAgent.captured_kwargs


@pytest.mark.asyncio
async def test_subagent_run_direct_does_not_branch_on_salesforce_name(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="direct sub-agent should not special-case by name")
    sub = NameOnlySalesforceSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id="RecordsAgent")

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_add_user_message_part(**_kwargs):
        return None

    async def _mock_reserve_conversation_part_seq_block(_conversation_id: str, block_size: int | None = None):
        return 0

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _mock_reserve_conversation_part_seq_block,
    )
    NameOnlySalesforceSubAgent.captured_request_context = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hi",
            "conversation_id": "c_salesforce_name_only",
            "message_id": "m_salesforce_name_only",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/RecordsAgent/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    request_context = NameOnlySalesforceSubAgent.captured_request_context
    assert request_context is not None
    assert "salesforce_context" not in request_context.runtime_prompt_blocks
    assert "salesforce_defaults" not in request_context.runtime_prompt_blocks


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_scope", [False, True])
@pytest.mark.parametrize("runtime_visibility", ["always", "direct_only"])
async def test_tool_run_aggregated_events_returns_events_key(
    test_registry, monkeypatch, selected_scope, runtime_visibility
):
    # Reuse same agent; register a trivial tool that returns a dict
    from framework.context.tool_context import get_auth_principal
    from framework.observability.usage_context import get_agent_id
    from framework.services.conversation_service import ConversationService
    from framework.tools.tool import Tool

    seen: dict[str, str | None] = {}

    def simple_tool(x: int = 1) -> dict:
        seen["agent_id"] = get_agent_id()
        seen["account_id"] = get_auth_principal().runtime_scope_path[-1]["scopeId"] if selected_scope else None
        return {"x": x}

    master = Agent(name="MainAgent", description="test2")
    master._db_agent_id = "db-agent-tool-test"
    t = Tool(name="simple_tool", description="d", func=simple_tool, runtime_visibility=runtime_visibility)
    sequence_ranges = []
    tool_run = t.run

    async def observe_run(*args, **kwargs):
        sequence_ranges.append((kwargs["initial_seq"], kwargs["seq_block_end"]))
        async for event in tool_run(*args, **kwargs):
            yield event

    monkeypatch.setattr(t, "run", observe_run)
    master.register_tool(t)
    agent_id = test_registry.register(master)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", AsyncMock(return_value=None))
    headers = {"Authorization": "Bearer test-token"}
    if selected_scope:
        headers.update(
            {
                "x-agentflow-scope-provider": "fabrikam",
                "x-agentflow-scope-type": "account",
                "x-agentflow-scope-id": "account-1",
            }
        )

        async def resolve_selected_scope(http_request, current_user):
            assert http_request.headers["x-agentflow-scope-id"] == "account-1"
            return _runtime_scoped_principal()

        monkeypatch.setattr(direct_run_endpoints, "get_execution_principal", resolve_selected_scope)
        # This test owns direct-tool context propagation. Its execution-principal
        # stand-in does not provision the independently tested KB scope authority.
        monkeypatch.setattr(
            direct_run_endpoints, "resolve_requested_agent_knowledge_base_scope", AsyncMock(return_value=None)
        )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "arguments": {"x": 7},
            "conversation_id": "c2",
            "message_id": "m2",
            "stream": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/simple_tool/run",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "events" in data and isinstance(data["events"], list)
        # Ensure an end event exists and carries result JSON
        end = next((e for e in data["events"] if e.get("type") == "end"), None)
        assert end is not None
        assert isinstance(end.get("content"), dict)
        assert "result" in end["content"]
        assert seen["agent_id"] == "db-agent-tool-test"
        assert seen["account_id"] == ("account-1" if selected_scope else None)

    [(initial_seq, seq_block_end)] = sequence_ranges
    assert seq_block_end - initial_seq == ConversationService.DEFAULT_SEQ_BLOCK_SIZE - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_visibility", ["always", "direct_only"])
async def test_tool_run_rejects_tool_disabled_after_cached_lookup(test_registry, monkeypatch, runtime_visibility):
    from framework.services.agent_tool_assignment_service import AgentToolAuthorityError
    from framework.tools.tool import Tool

    ran = False

    def stale_tool() -> dict:
        nonlocal ran
        ran = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="stale direct tool")
    master._db_agent_id = "db-agent-tool-race"
    master.register_tool(
        Tool(name="stale_tool", description="stale", func=stale_tool, runtime_visibility=runtime_visibility)
    )
    agent_id = test_registry.register(master)
    monkeypatch.setattr(
        direct_run_endpoints,
        "require_active_agent_tools",
        AsyncMock(side_effect=AgentToolAuthorityError(["stale_tool"])),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/stale_tool/run",
            json={
                "arguments": {},
                "conversation_id": "c_tool_race",
                "message_id": "m_tool_race",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    assert "no longer available" in resp.json()["detail"]
    assert ran is False


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_source", ["signed_runtime", "selected_admin"])
@pytest.mark.parametrize("denied_resource", ["tool", "integration"])
@pytest.mark.parametrize("runtime_visibility", ["always", "direct_only"])
async def test_tool_run_direct_rejects_runtime_scope_denial(
    app_dependency_overrides, test_registry, monkeypatch, principal_source, denied_resource, runtime_visibility
):
    from framework.tools.tool import Tool

    ran = False

    def scoped_off_tool() -> dict:
        nonlocal ran
        ran = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="scoped direct tool")
    integration_id = "6e48246f-9b7a-4cd7-9c1d-c8d95575c30f"
    master.register_tool(
        Tool(
            name="scoped_off_tool",
            description="scoped",
            func=scoped_off_tool,
            runtime_visibility=runtime_visibility,
            integration_dependencies=[{"provider_id": integration_id}] if denied_resource == "integration" else None,
        )
    )
    agent_id = test_registry.register(master)
    principal = _runtime_scoped_principal(
        resource_decisions=[
            _runtime_denial(denied_resource, integration_id if denied_resource == "integration" else "scoped_off_tool")
        ],
    )

    headers = {"Authorization": "Bearer test-token"}
    if principal_source == "signed_runtime":

        async def _scoped_user():
            return principal

        app_dependency_overrides[get_current_principal] = _scoped_user
    else:
        headers.update(
            {
                "x-agentflow-scope-provider": "fabrikam",
                "x-agentflow-scope-type": "account",
                "x-agentflow-scope-id": "account-1",
            }
        )

        async def resolve_selected_scope(http_request, current_user):
            assert http_request.headers["x-agentflow-scope-id"] == "account-1"
            assert not current_user.runtime_scope_path
            return principal

        monkeypatch.setattr(direct_run_endpoints, "get_execution_principal", resolve_selected_scope)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/scoped_off_tool/run",
            json={"arguments": {}, "stream": False},
            headers=headers,
        )

    assert resp.status_code == 404
    assert ran is False


@pytest.mark.asyncio
async def test_tool_run_direct_rejects_signed_parent_agent_denial_before_execution(
    app_dependency_overrides, test_registry, monkeypatch
):
    from framework.tools.tool import Tool

    ran = False

    def scoped_tool() -> dict:
        nonlocal ran
        ran = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="scoped parent direct tool")
    master._db_agent_id = "db-agent-parent-denied"
    master.register_tool(Tool(name="scoped_tool", description="scoped", func=scoped_tool))
    agent_id = test_registry.register(master)
    principal = _runtime_scoped_principal(
        resource_decisions=[_runtime_denial("agent", "db-agent-parent-denied")],
    )

    async def _scoped_user():
        return principal

    app_dependency_overrides[get_current_principal] = _scoped_user
    resolve_conversation = AsyncMock()
    monkeypatch.setattr(direct_run_endpoints, "resolve_or_create_conversation", resolve_conversation)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/scoped_tool/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 404
    assert resp.json()["detail"] == f"Agent with ID '{agent_id}' not found"
    assert ran is False
    resolve_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_run_direct_rejects_signed_sub_agent_owner_denial_before_execution(
    app_dependency_overrides, test_registry
):
    from framework.tools.tool import Tool

    ran = False

    def scoped_tool() -> dict:
        nonlocal ran
        ran = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="scoped sub-agent owner direct tool")
    sub_agent = MinimalSubAgent()
    sub_agent.register_tool(Tool(name="scoped_tool", description="scoped", func=scoped_tool))
    master.register_sub_agent(sub_agent)
    master.register_sub_agent_id(sub_agent.id)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub_agent.id, sub_agent.name}:
            return sub_agent
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    principal = _runtime_scoped_principal(
        resource_decisions=[_runtime_denial("sub_agent", sub_agent.id)],
    )

    async def _scoped_user():
        return principal

    app_dependency_overrides[get_current_principal] = _scoped_user
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/scoped_tool/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Tool 'scoped_tool' not found"
    assert ran is False


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_source", ["signed_runtime", "selected_admin"])
async def test_subagent_run_direct_rejects_runtime_scope_denial(
    app_dependency_overrides, test_registry, monkeypatch, principal_source
):
    master = Agent(name="MainAgent", description="scoped direct sub-agent")
    sub_agent = MinimalSubAgent()
    master.register_sub_agent(sub_agent)
    agent_id = test_registry.register(master)
    principal = _runtime_scoped_principal(
        resource_decisions=[_runtime_denial("sub_agent", str(sub_agent.id))],
    )
    headers = {"Authorization": "Bearer test-token"}
    if principal_source == "signed_runtime":

        async def _scoped_user():
            return principal

        app_dependency_overrides[get_current_principal] = _scoped_user
    else:
        headers.update(
            {
                "x-agentflow-scope-provider": "fabrikam",
                "x-agentflow-scope-type": "account",
                "x-agentflow-scope-id": "account-1",
            }
        )

        async def resolve_selected_scope(http_request, current_user):
            assert http_request.headers["x-agentflow-scope-id"] == "account-1"
            assert not current_user.runtime_scope_path
            return principal

        monkeypatch.setattr(sub_agent_start_service, "get_execution_principal", resolve_selected_scope)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/{sub_agent.id}/run",
            json={"message": "run", "message_id": "m_scope_denial", "stream": False, "verbose": False},
            headers=headers,
        )

    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route", ["agents/selected-agent/tools/scoped_tool/run", "agents/selected-agent/sub-agents/scoped_subagent/run"]
)
async def test_direct_runs_reject_scope_override_on_sealed_runtime_session(
    app_dependency_overrides, test_registry, monkeypatch, route
):
    principal = _runtime_scoped_principal().model_copy(update={"token_use": RUNTIME_SESSION_TOKEN_USE})

    async def signed_user():
        return principal

    app_dependency_overrides[get_current_principal] = signed_user
    lookup = AsyncMock(side_effect=AssertionError("Denied selection must not load an agent"))
    monkeypatch.setattr(direct_run_endpoints, "get_agent_by_id", lookup)
    monkeypatch.setattr(sub_agent_start_service, "require_sub_agent", lookup)
    body = (
        {"arguments": {}, "stream": False}
        if "/tools/" in route
        else {
            "message": "run",
            "message_id": "m_scope_override",
            "stream": False,
        }
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/{route}",
            json=body,
            headers={
                "Authorization": "Bearer test-token",
                "x-agentflow-scope-provider": "fabrikam",
                "x-agentflow-scope-type": "account",
                "x-agentflow-scope-id": "another-account",
            },
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "Runtime session scope cannot be overridden by request headers."
    lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_skills", [None, ["skill-scoped"]])
@pytest.mark.parametrize("configured_artifacts", [None, [], ["artifact-scoped"]])
async def test_subagent_run_direct_applies_signed_settings_and_effective_resource_maximum(
    app_dependency_overrides, test_registry, monkeypatch, configured_skills, configured_artifacts
):
    master = Agent(name="MainAgent", description="scoped direct sub-agent context")
    sub_agent = MinimalSubAgent()
    sub_agent._db_agent_id = "db-sub-agent-scoped-context"
    master.register_sub_agent(sub_agent)
    agent_id = test_registry.register(master)
    principal = _runtime_scoped_principal(
        effective_config={
            "settings": {"capabilities": {"memoryEnabled": False}},
            "resources": {
                **({"skills": configured_skills} if configured_skills is not None else {}),
                **({"artifacts": configured_artifacts} if configured_artifacts is not None else {}),
            },
        },
        effective_resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-scoped"},
            {"resource_type": "skill", "resource_id": "skill-scoped"},
            {"resource_type": "artifact", "resource_id": "artifact-scoped"},
        ],
        governed_resource_types=["knowledge_base", "skill", "artifact"],
    )
    captured: dict[str, object] = {}

    async def _scoped_user():
        return principal

    def _capture_agent_defaults(request, user_settings, agent):
        captured["settings"] = user_settings
        captured["request_resources"] = (
            request.knowledge_bases,
            request.skills,
            request.artifacts,
        )
        request.memory_policy = MemoryPolicy()

    async def _capture_kb_scope(*, requested_kb_ids, **_kwargs):
        captured["knowledge_bases"] = requested_kb_ids
        return requested_kb_ids

    async def _create_conversation(*_args, **kwargs):
        return _conversation_stub(
            "c_scoped_context",
            agent_id=kwargs.get("agent_id", "db-sub-agent-scoped-context"),
            origin_type=kwargs.get("origin_type"),
        )

    app_dependency_overrides[get_current_principal] = _scoped_user
    monkeypatch.setattr(sub_agent_start_service, "apply_agent_defaults", _capture_agent_defaults)
    monkeypatch.setattr(
        sub_agent_start_service,
        "resolve_requested_agent_knowledge_base_scope",
        _capture_kb_scope,
    )
    monkeypatch.setattr(sub_agent_start_service, "set_skills", lambda value: captured.setdefault("skills", value))
    monkeypatch.setattr(sub_agent_start_service, "set_artifacts", lambda value: captured.setdefault("artifacts", value))
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "create_conversation",
        _create_conversation,
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "add_user_message_part",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "automatic_knowledge_search",
        AsyncMock(return_value=AutomaticKnowledgeSearch(None, ())),
    )
    monkeypatch.setattr(
        sub_agent_start_service, "prime_tenant_artifact_types_best_effort", AsyncMock(return_value=None)
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/{sub_agent.id}/run",
            json={"message": "run", "message_id": "m_scoped_context", "stream": False, "verbose": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert captured["settings"]["capabilities"]["memoryEnabled"] is False
    assert captured["request_resources"] == (["kb-scoped"], configured_skills, configured_artifacts)
    # The signed binding is a maximum, not an implicit selection. Omitted KBs
    # still resolve from the sub-agent's own assignments and are intersected
    # with the runtime scope by the resolver.
    assert captured["knowledge_bases"] is None
    # Sparse skill/artifact bindings preserve assignments and explicit limits.
    assert captured.get("skills") == configured_skills
    assert captured.get("artifacts") == configured_artifacts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_field", "requested_id", "allowed_binding"),
    [
        ("knowledge_bases", "kb-denied", {"resource_type": "knowledge_base", "resource_id": "kb-allowed"}),
        ("skills", "skill-denied", {"resource_type": "skill", "resource_id": "skill-allowed"}),
        ("artifacts", "artifact-denied", {"resource_type": "artifact", "resource_id": "artifact-allowed"}),
    ],
)
async def test_subagent_run_direct_rejects_resource_requests_that_broaden_signed_maximum(
    app_dependency_overrides,
    test_registry,
    monkeypatch,
    request_field,
    requested_id,
    allowed_binding,
):
    master = Agent(name="MainAgent", description="scoped direct sub-agent maximum")
    sub_agent = MinimalSubAgent()
    master.register_sub_agent(sub_agent)
    agent_id = test_registry.register(master)
    principal = _runtime_scoped_principal(
        effective_config={"resources": {request_field: [allowed_binding["resource_id"]]}},
        effective_resource_bindings=[allowed_binding],
        governed_resource_types=[allowed_binding["resource_type"]],
    )
    resolve_conversation = AsyncMock()

    async def _scoped_user():
        return principal

    app_dependency_overrides[get_current_principal] = _scoped_user
    monkeypatch.setattr(sub_agent_start_service, "resolve_or_create_conversation", resolve_conversation)
    payload = {
        "message": "run",
        "message_id": f"m_scoped_{request_field}",
        "stream": False,
        "verbose": False,
        request_field: [requested_id],
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/{sub_agent.id}/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 403
    assert requested_id in resp.json()["detail"]
    resolve_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_run_direct_fails_closed_when_tool_missing_from_fingerprint_snapshot(test_registry, monkeypatch):
    """Fail-closed pin: a requested tool absent from the runtime's own fingerprint
    snapshot must 409 even when the live DB row is active. Factory-built runtimes
    always fingerprint every hydrated tool, so a missing entry means the runtime is
    stale relative to its construction snapshot — the policy comparison must run
    against an empty expected map (mismatch -> 409), never be skipped via None."""
    from framework.services.agent_tool_assignment_service import (
        ActiveAgentToolAssignments,
        require_active_agent_tools,
    )
    from framework.tools.tool import Tool

    ran = False

    def orphan_tool() -> dict:
        nonlocal ran
        ran = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="snapshot pin")
    master._db_agent_id = "db-agent-snapshot-pin"
    master.register_tool(Tool(name="orphan_tool", description="d", func=orphan_tool))
    master._active_tool_policy_fingerprints = {}
    agent_id = test_registry.register(master)

    # Real authority check; only the DB row fetch underneath is patched. The
    # live side reports the tool active with a fingerprint the runtime never saw.
    monkeypatch.setattr(direct_run_endpoints, "require_active_agent_tools", require_active_agent_tools)
    live = {
        "db-agent-snapshot-pin": ActiveAgentToolAssignments(
            agent_id="db-agent-snapshot-pin",
            agent_name="MainAgent",
            tool_fingerprints=(("orphan_tool", "fp-live"),),
        )
    }
    monkeypatch.setattr(
        "framework.services.agent_tool_assignment_service.get_active_agent_tool_assignments",
        AsyncMock(return_value=live),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/orphan_tool/run",
            json={
                "arguments": {},
                "conversation_id": "c_snapshot_pin",
                "message_id": "m_snapshot_pin",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    assert "orphan_tool" in resp.json()["detail"]
    assert ran is False


@pytest.mark.asyncio
async def test_subagent_run_rejects_relationship_disabled_after_cached_lookup(test_registry, monkeypatch):
    from framework.services.agent_relationship_authority_service import InactiveSubAgentRelationshipError

    master = Agent(name="MainAgent", description="stale direct sub-agent")
    sub_agent = MinimalSubAgent()
    master.register_sub_agent(sub_agent)
    agent_id = test_registry.register(master)

    async def _get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=sub_agent.id)

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _get_conversation)
    monkeypatch.setattr(
        sub_agent_start_service,
        "require_active_sub_agent_relationships",
        AsyncMock(side_effect=InactiveSubAgentRelationshipError([sub_agent.id])),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/{sub_agent.id}/run",
            json={
                "message": "run",
                "conversation_id": "c_relationship_race",
                "message_id": "m_relationship_race",
                "stream": False,
                "verbose": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    assert "no longer available" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_debug", "expected_persist"),
    [(False, False), (True, True)],
)
async def test_tool_run_direct_persists_trace_phases_only_when_debug(
    test_registry, monkeypatch, request_debug, expected_persist
):
    from framework.tools.tool import Tool

    captured_run_kwargs: dict[str, Any] = {}

    def simple_tool() -> dict:
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct tool trace persistence")
    master._db_agent_id = "db-agent-tool-lane"
    tool = Tool(name="lane_tool", description="d", func=simple_tool)
    master.register_tool(tool)
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(
            conversation_id,
            agent_id="db-agent-tool-lane",
            origin_type="direct_tool_chat",
        )

    async def _capturing_run(**kwargs):
        captured_run_kwargs.update(kwargs)
        yield Event.end(
            call_id=kwargs["call_id"],
            result={"ok": True},
            root_call_id=kwargs["root_call_id"],
            seq=1,
        )

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(tool, "run", _capturing_run)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/lane_tool/run",
            json={
                "arguments": {},
                "conversation_id": "conv_lane_tool",
                "message_id": "m_lane_tool",
                "stream": False,
                "debug": request_debug,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert captured_run_kwargs["persist_trace_phases"] is expected_persist


@pytest.mark.asyncio
async def test_chat_rejects_new_agent_lab_origin_conversation(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="regular chat cannot mint Agent Lab conversations")
    master._db_agent_id = "db-agent-chat-agent-lab"
    agent_id = test_registry.register(master)
    create_conversation = AsyncMock()
    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", create_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "hi",
                "message_id": "m_agent_lab_origin",
                "origin_type": "agent_lab",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Agent Lab conversations must be created through Agent Lab"
    create_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_request_lock_unavailability_reaches_registered_asgi_contract(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="request lock error contract")
    agent_id = test_registry.register(master)
    lock_mock = AsyncMock(side_effect=RequestLockUnavailable(retry_after_seconds=37))
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", lock_mock)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "hi",
                "message_id": "m_request_lock_unavailable",
                "stream": False,
            },
            headers={
                "Authorization": "Bearer test-token",
                "X-Request-ID": "req-lock-unavailable",
            },
        )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "37"
    assert response.json() == {
        "details": None,
        "error": "request_coordination_unavailable",
        "error_source": "agentflow",
        "error_category": "request_coordination",
        "retryable": True,
        "message": "Request coordination is temporarily unavailable. Retry shortly.",
        "code": "request_coordination_unavailable",
        "request_id": "req-lock-unavailable",
        "retry_after_seconds": 37,
        "detail": "Request coordination is temporarily unavailable. Retry shortly.",
    }


@pytest.mark.asyncio
async def test_chat_second_lock_unavailability_releases_stream_capacity(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="conversation lock error contract")
    agent_id = test_registry.register(master)
    lock_mock = AsyncMock(side_effect=request_lock_outcomes(True, RequestLockUnavailable(retry_after_seconds=29)))
    release_lock_mock = AsyncMock(return_value=None)
    sse_lease = Mock()
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", lock_mock)
    record_request_lock_releases(monkeypatch, release_lock_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "hi",
                "conversation_id": "conv_second_lock_unavailable",
                "message_id": "msg_second_lock_unavailable",
                "stream": True,
            },
            headers={
                "Authorization": "Bearer test-token",
                "X-Request-ID": "req-second-lock-unavailable",
            },
        )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "29"
    assert response.json()["error_category"] == "request_coordination"
    assert response.json()["retryable"] is True
    sse_lease.release.assert_called_once_with()
    release_lock_mock.assert_awaited_once_with(
        "test-tenant",
        f"conv_second_lock_unavailable:agent:{agent_id}",
        "msg_second_lock_unavailable",
        owner_token=TEST_LOCK_OWNER,
    )
    execution_endpoints.agent_chat_runtime.start_conversation_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_direct_subagent_prompt_config_timeout_reaches_registered_asgi_contract(
    test_registry,
    monkeypatch,
    stream,
):
    master = Agent(name="MainAgent", description="direct sub-agent prompt config contract")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        return sub if subagent_id in {sub.id, sub.name} else None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=sub.id)

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _get_conversation)
    monkeypatch.setattr(
        sub_agent_start_service,
        "prepare_agent_chat_run",
        AsyncMock(side_effect=PromptConfigReadTimeout),
    )
    release_lock_mock = AsyncMock(return_value=None)
    sse_lease = Mock()
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", AsyncMock(side_effect=grant_request_lock))
    record_request_lock_releases(monkeypatch, release_lock_mock)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/{sub.id}/run",
            json={
                "message": "hi",
                "conversation_id": f"conv_prompt_timeout_{stream}",
                "message_id": f"msg_prompt_timeout_{stream}",
                "stream": stream,
            },
            headers={
                "Authorization": "Bearer test-token",
                "X-Request-ID": f"req-prompt-timeout-{stream}",
            },
        )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json() == {
        "details": None,
        "error": "prompt_config_unavailable",
        "error_source": "agentflow",
        "error_category": "required_context",
        "retryable": True,
        "message": "Prompt configuration is temporarily unavailable. Retry shortly.",
        "code": "prompt_config_unavailable",
        "request_id": f"req-prompt-timeout-{stream}",
        "retry_after_seconds": 1,
        "detail": "Prompt configuration is temporarily unavailable. Retry shortly.",
    }
    execution_endpoints.agent_chat_runtime.start_conversation_run.assert_awaited_once()
    settlement = execution_endpoints.agent_chat_runtime.settle_conversation_run
    settlement.assert_awaited_once()
    assert settlement.await_args.kwargs["run_id"] == (
        execution_endpoints.agent_chat_runtime.start_conversation_run.return_value
    )
    assert settlement.await_args.kwargs["status"] == "failed"
    release_lock_mock.assert_any_await(
        "test-tenant",
        f"conv_prompt_timeout_{stream}",
        f"msg_prompt_timeout_{stream}",
        owner_token=TEST_LOCK_OWNER,
    )
    release_lock_mock.assert_any_await(
        "test-tenant",
        f"conv_prompt_timeout_{stream}",
        execution_endpoints.CONVERSATION_TURN_LOCK_MESSAGE,
        owner_token=TEST_LOCK_OWNER,
    )
    if stream:
        sse_lease.release.assert_called_once_with()
    else:
        sse_lease.release.assert_not_called()


@pytest.mark.asyncio
async def test_tool_run_direct_rejects_sub_agent_entries(test_registry):
    master = Agent(name="MainAgent", description="direct sub-agent boundary")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    agent_id = test_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/Mini/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "is a sub-agent" in detail
    assert f"/api/v1/agents/{agent_id}/sub-agents/{sub.id}/run" in detail


@pytest.mark.asyncio
async def test_tool_run_direct_enforces_user_auth_policy(test_registry):
    from framework.tools.tool import Tool

    def user_auth_tool() -> dict:
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct user auth policy")
    master.register_tool(Tool(name="user_auth_tool", description="d", func=user_auth_tool, auth="user"))
    agent_id = test_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/user_auth_tool/run",
            json={"arguments": {}, "stream": False},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Tool 'user_auth_tool' requires user auth from the active request."


@pytest.mark.asyncio
async def test_tool_run_generates_ids_when_omitted(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    def simple_tool() -> dict:
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct generated ids")
    master.register_tool(Tool(name="generated_id_tool", description="d", func=simple_tool))
    agent_id = test_registry.register(master)

    async def _mock_create_conversation(**kwargs):
        return _conversation_stub(
            "conv_tool_test01",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/generated_id_tool/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["conversation_id"] == "conv_tool_test01"
    assert data["message_id"].startswith("msg_")


@pytest.mark.asyncio
async def test_tool_run_direct_rejects_blocking_false(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    master = Agent(name="MainAgent", description="direct blocking contract")
    master.register_tool(Tool(name="direct_blocking_tool", description="d", func=lambda: {"ok": True}))
    agent_id = test_registry.register(master)

    resolve_conversation = AsyncMock(
        return_value=execution_endpoints.ConversationResolveResult(was_created=True, conversation=None)
    )
    monkeypatch.setattr(direct_run_endpoints, "resolve_or_create_conversation", resolve_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/direct_blocking_tool/run",
            json={"arguments": {"blocking": False}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "Direct tool execution only supports blocking=true; omit blocking or set it to true."
    )
    resolve_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_run_duplicate_idempotency_returns_409(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    master = Agent(name="MainAgent", description="direct dedup")
    master.register_tool(Tool(name="dedup_tool", description="d", func=lambda: {"ok": True}))
    agent_id = test_registry.register(master)

    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", AsyncMock(return_value=None))
    resolve_conversation = AsyncMock(
        return_value=execution_endpoints.ConversationResolveResult(was_created=True, conversation=None)
    )
    monkeypatch.setattr(direct_run_endpoints, "resolve_or_create_conversation", resolve_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/dedup_tool/run",
            json={"arguments": {}, "stream": False, "idempotency_key": "idem-1"},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    # The lock acquires before any DB work — duplicate retry must short-circuit.
    resolve_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_run_streaming_rejects_capacity_before_durable_state(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    master = Agent(name="MainAgent", description="direct stream capacity")
    master.register_tool(Tool(name="stream_capacity_tool", description="d", func=lambda: {"ok": True}))
    agent_id = test_registry.register(master)

    resolve_conversation = AsyncMock(
        return_value=execution_endpoints.ConversationResolveResult(
            was_created=False, conversation=types.SimpleNamespace(id="conv-capacity")
        )
    )
    start_run = AsyncMock(return_value="run-tool-capacity")
    start_execution_part = AsyncMock(return_value=None)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(direct_run_endpoints, "resolve_or_create_conversation", resolve_conversation)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)
    monkeypatch.setattr(direct_run_endpoints.ExecutionService, "start_execution_part", start_execution_part)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/stream_capacity_tool/run",
            json={
                "arguments": {},
                "conversation_id": "c_tool_capacity",
                "message_id": "m_tool_capacity",
                "stream": True,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 503
    resolve_conversation.assert_not_awaited()
    start_run.assert_not_awaited()
    start_execution_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_run_stream_requires_conversation_run_before_handoff(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    master = Agent(name="MainAgent", description="direct stream run tracking")
    master.register_tool(Tool(name="stream_run_required_tool", description="d", func=lambda: {"ok": True}))
    agent_id = test_registry.register(master)

    resolve_conversation = AsyncMock(
        return_value=execution_endpoints.ConversationResolveResult(
            was_created=False,
            conversation=types.SimpleNamespace(id="conv-run-required", metadata={}, origin_type="direct_tool_chat"),
        )
    )
    start_run = AsyncMock(return_value=None)
    start_execution_part = AsyncMock(return_value=None)
    sse_lease = Mock()
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))
    monkeypatch.setattr(direct_run_endpoints, "resolve_or_create_conversation", resolve_conversation)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)
    monkeypatch.setattr(direct_run_endpoints.ExecutionService, "start_execution_part", start_execution_part)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/stream_run_required_tool/run",
            json={
                "arguments": {},
                "conversation_id": "c_tool_run_required",
                "message_id": "m_tool_run_required",
                "stream": True,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Persisted direct execution requires its durable run"
    resolve_conversation.assert_awaited_once()
    start_run.assert_awaited_once()
    start_execution_part.assert_not_awaited()
    sse_lease.release.assert_called_once_with()


@pytest.mark.asyncio
async def test_tool_run_direct_honors_agent_approval_override(test_registry, monkeypatch):
    from framework.models.approval_models import ApprovalConfig, ApprovalResponse, ApprovalStatus
    from framework.services import executable_approval as approval_module
    from framework.tools.tool import Tool

    class _FakeApprovalManager:
        request = None

        async def register_pending_request(self, request, *, escalate_on_timeout):
            _ = escalate_on_timeout
            self.request = request
            future = asyncio.get_running_loop().create_future()
            future.set_result(
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.DENIED,
                    approver="tester",
                    reason="blocked",
                )
            )
            return future

    fake_manager = _FakeApprovalManager()
    monkeypatch.setattr(approval_module, "get_approval_manager", lambda: fake_manager)

    executed = False

    def gated_tool() -> dict:
        nonlocal executed
        executed = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct approval override")
    master.register_tool(Tool(name="gated_tool", description="d", func=gated_tool))
    master.tool_manager.set_approval_override(
        "gated_tool",
        ApprovalConfig(enabled=True, timeout_seconds=30),
    )
    agent_id = test_registry.register(master)

    async def _mock_create_conversation(**kwargs):
        return _conversation_stub(
            "conv_gated_test",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/gated_tool/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    events = resp.json()["events"]
    assert fake_manager.request is not None
    assert any(event.get("type") == "approval_required" for event in events)
    assert any(event.get("type") == "approval_denied" for event in events)
    assert not executed


@pytest.mark.asyncio
async def test_tool_run_direct_blocks_tool_disabled_during_approval_wait(test_registry, monkeypatch):
    """A tool disabled mid-approval-wait must not execute after approval: the
    on_approved recheck raises the authority error through the tool-error path."""
    from framework.models.approval_models import ApprovalConfig, ApprovalResponse, ApprovalStatus
    from framework.services import executable_approval as approval_module
    from framework.services.agent_tool_assignment_service import AgentToolAuthorityError
    from framework.tools.tool import Tool

    class _FakeApprovalManager:
        async def register_pending_request(self, request, *, escalate_on_timeout):
            _ = escalate_on_timeout
            future = asyncio.get_running_loop().create_future()
            future.set_result(
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.APPROVED,
                    approver="tester",
                )
            )
            return future

    monkeypatch.setattr(approval_module, "get_approval_manager", lambda: _FakeApprovalManager())

    executed = False

    def gated_tool() -> dict:
        nonlocal executed
        executed = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct approval race")
    master.register_tool(Tool(name="gated_tool", description="d", func=gated_tool))
    master.tool_manager.set_approval_override(
        "gated_tool",
        ApprovalConfig(enabled=True, timeout_seconds=30),
    )
    agent_id = test_registry.register(master)

    # The pre-run check sees the tool active; the post-approval recheck sees it disabled.
    authority_check = AsyncMock(side_effect=[None, AgentToolAuthorityError(["gated_tool"])])
    monkeypatch.setattr(direct_run_endpoints, "require_active_agent_tools", authority_check)

    async def _mock_create_conversation(**kwargs):
        return _conversation_stub(
            "conv_gated_race_test",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/gated_tool/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    events = resp.json()["events"]
    assert any(event.get("type") == "approval_required" for event in events)
    error_events = [event for event in events if event.get("type") == "error"]
    assert len(error_events) == 1
    assert error_events[0]["content"]["error_type"] == "AgentToolAuthorityError"
    assert error_events[0]["content"]["error_category"] == "internal_error"
    assert error_events[0]["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert authority_check.await_count == 2
    assert not executed


@pytest.mark.asyncio
async def test_tool_run_stream_releases_sse_slot_once(test_registry, monkeypatch):
    from framework.streaming.capacity import SseSlotLease
    from framework.tools.tool import Tool

    def streaming_tool() -> dict:
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct stream release")
    master.register_tool(Tool(name="streaming_tool", description="d", func=streaming_tool))
    agent_id = test_registry.register(master)

    semaphore = asyncio.Semaphore(0)
    sse_lease = SseSlotLease(semaphore=semaphore)
    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))

    async def _mock_create_conversation(**kwargs):
        return _conversation_stub(
            "conv_stream_test",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)

    transport = ASGITransport(app=app)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as ac,
        ac.stream(
            "POST",
            f"/api/v1/agents/{agent_id}/tools/streaming_tool/run",
            json={"arguments": {}, "stream": True},
            headers={"Authorization": "Bearer test-token"},
        ) as resp,
    ):
        assert resp.status_code == 200
        async for _chunk in resp.aiter_text():
            pass

    assert sse_lease.released is True
    assert semaphore._value == 1


@pytest.mark.asyncio
async def test_tool_run_stream_response_failure_does_not_schedule_detached_consumer(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    def streaming_tool() -> dict:
        return {"ok": True}

    master = Agent(name="MainAgent", description="direct stream response failure")
    master.register_tool(Tool(name="streaming_response_fail_tool", description="d", func=streaming_tool))
    agent_id = test_registry.register(master)

    start_run = AsyncMock(return_value="run-tool-stream-fail")
    finish_run = AsyncMock(return_value=None)
    fire_and_forget = Mock()
    sse_lease = Mock()

    def _raise_create_sse_response(_event_generator, **_kwargs):
        raise RuntimeError("sse construction failed")

    monkeypatch.setattr("framework.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=sse_lease))
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", start_run)
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(detached_stream_endpoints, "fire_and_forget", fire_and_forget)
    monkeypatch.setattr(detached_stream_endpoints, "create_sse_response", _raise_create_sse_response)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/streaming_response_fail_tool/run",
            json={
                "arguments": {},
                "conversation_id": "c_tool_stream_fail",
                "message_id": "m_tool_stream_fail",
                "stream": True,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 500
    fire_and_forget.assert_not_called()
    sse_lease.release.assert_called_once_with()
    finish_run.assert_awaited_once_with(
        run_id="run-tool-stream-fail",
        status="failed",
        error_info={
            "error_type": "RuntimeError",
            "error_message": "We couldn't complete your request. Please try again.",
            "error_source": "agentflow",
            "error_category": "internal_error",
            "retryable": True,
            "request_id": ANY,
        },
    )
    assert resp.json()["detail"] == "Internal error"


@pytest.mark.asyncio
async def test_tool_run_http_exception_finalizes_with_controlled_error_copy(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    def http_error_tool() -> dict:
        return {"ok": True}

    main = Agent(name="MainAgent", description="direct HTTP failure")
    main.register_tool(Tool(name="http_error_tool", description="d", func=http_error_tool))
    agent_id = test_registry.register(main)

    finish_run = AsyncMock(return_value=None)

    async def _raise_http_exception(_conversation_id: str, block_size: int = 1):  # noqa: ARG001
        raise HTTPException(status_code=409, detail="seq unavailable")

    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _raise_http_exception,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/http_error_tool/run",
            json={"arguments": {}, "conversation_id": "c_tool_http_fail", "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    finish_run.assert_awaited_once()
    assert finish_run.await_args.kwargs["run_id"] == "run-api-test"
    assert finish_run.await_args.kwargs["status"] == "failed"
    error_info = finish_run.await_args.kwargs["error_info"]
    assert error_info["error_type"] == "HTTPException"
    assert error_info["error_message"] == "We couldn't complete your request. Please try again."
    assert error_info["error_category"] == "internal_error"
    assert error_info["request_id"].startswith("tool_")


@pytest.mark.asyncio
async def test_tool_run_sets_sub_agent_context_for_sub_agent_tool(test_registry, monkeypatch):
    from framework.observability.usage_context import get_agent_id
    from framework.tools.tool import Tool

    seen: dict[str, str | None] = {}

    def sub_agent_tool() -> dict:
        seen["agent_id"] = get_agent_id()
        return {"ok": True}

    master = Agent(name="MainAgent", description="parent")
    master._db_agent_id = "db-parent-agent"
    sub = MinimalSubAgent()
    sub._db_agent_id = "db-sub-agent"
    sub.register_tool(Tool(name="sub_agent_tool", description="d", func=sub_agent_tool))
    master.register_sub_agent(sub)
    master.register_sub_agent_id(sub.id)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", AsyncMock(return_value=None))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/sub_agent_tool/run",
            json={
                "arguments": {},
                "conversation_id": "c-sub-tool",
                "message_id": "m-sub-tool",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert seen["agent_id"] == "db-sub-agent"


@pytest.mark.asyncio
async def test_tool_run_idempotency_key_rejects_duplicate_in_flight(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    def simple_tool(x: int = 1) -> dict:
        return {"x": x}

    master = Agent(name="MainAgent", description="idempotency duplicate")
    master.register_tool(Tool(name="simple_tool", description="d", func=simple_tool))
    agent_id = test_registry.register(master)

    try_lock = AsyncMock(return_value=None)
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", try_lock)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", AsyncMock(return_value=None))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/simple_tool/run",
            json={
                "arguments": {"x": 7},
                "conversation_id": "c2",
                "message_id": "m2",
                "idempotency_key": "toolrun-c2-m2",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 409
    # Direct-tool dedup keys on the (agent, tool, idempotency_key) tuple
    # because the actual conversation_id is server-resolved AFTER the lock.
    try_lock.assert_awaited_once_with(
        tenant_id="test-tenant",
        conversation_id=f"direct_tool:{agent_id}:simple_tool",
        message_id="toolrun-c2-m2",
        ttl_sec=30,
    )


@pytest.mark.asyncio
async def test_tool_run_idempotency_key_releases_after_non_stream_completion(test_registry, monkeypatch):
    from framework.tools.tool import Tool

    def simple_tool(x: int = 1) -> dict:
        return {"x": x}

    master = Agent(name="MainAgent", description="idempotency release")
    master.register_tool(Tool(name="simple_tool", description="d", func=simple_tool))
    agent_id = test_registry.register(master)

    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", AsyncMock(side_effect=grant_request_lock))
    release_lock = AsyncMock(return_value=None)
    record_request_lock_releases(monkeypatch, release_lock)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", AsyncMock(return_value=None))

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=agent_id)

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/simple_tool/run",
            json={
                "arguments": {"x": 7},
                "conversation_id": "c2",
                "message_id": "m2",
                "idempotency_key": "toolrun-c2-m2",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    # Release matches the dedup lock key (agent:tool:idempotency_key).
    release_lock.assert_awaited_once_with(
        "test-tenant",
        f"direct_tool:{agent_id}:simple_tool",
        "toolrun-c2-m2",
        owner_token=TEST_LOCK_OWNER,
    )


@pytest.mark.asyncio
async def test_tool_run_direct_honors_sub_agent_approval_override_by_tool_id(test_registry, monkeypatch):
    from framework.models.approval_models import ApprovalConfig, ApprovalResponse, ApprovalStatus
    from framework.services import executable_approval as approval_module
    from framework.tools.tool import Tool

    class _FakeApprovalManager:
        request = None

        async def register_pending_request(self, request, *, escalate_on_timeout):
            _ = escalate_on_timeout
            self.request = request
            future = asyncio.get_running_loop().create_future()
            future.set_result(
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.DENIED,
                    approver="tester",
                    reason="blocked",
                )
            )
            return future

    fake_manager = _FakeApprovalManager()
    monkeypatch.setattr(approval_module, "get_approval_manager", lambda: fake_manager)

    executed = False

    def gated_sub_agent_tool() -> dict:
        nonlocal executed
        executed = True
        return {"ok": True}

    master = Agent(name="MainAgent", description="parent")
    sub = MinimalSubAgent()
    sub_tool = Tool(name="gated_sub_agent_tool", description="d", func=gated_sub_agent_tool)
    sub.register_tool(sub_tool)
    sub.tool_manager.set_approval_override(
        sub_tool.name,
        ApprovalConfig(enabled=True, timeout_seconds=30),
    )
    master.register_sub_agent(sub)
    master.register_sub_agent_id(sub.id)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_create_conversation(**kwargs):
        return _conversation_stub(
            "conv_subgated_test",
            agent_id=kwargs.get("agent_id", agent_id),
            origin_type=kwargs.get("origin_type"),
        )

    monkeypatch.setattr(execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/tools/{sub_tool.id}/run",
            json={"arguments": {}, "stream": False},
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    events = resp.json()["events"]
    assert fake_manager.request is not None
    assert any(event.get("type") == "approval_required" for event in events)
    assert any(event.get("type") == "approval_denied" for event in events)
    assert not executed


@pytest.mark.asyncio
async def test_chat_handles_conversation_create_race(test_registry, monkeypatch):
    """Origin-based dedup race: two concurrent new-thread requests with the
    same ``(owner_user_id, origin_type, origin_id)`` end up on the same row. The loser
    gets ``was_created=False`` and the winner's conversation back.
    """
    master = Agent(name="MainAgent", description="chat race-safe conversation create")
    agent_id = test_registry.register(master)

    get_or_create_calls = {"count": 0}
    user_parts: list[dict[str, object]] = []
    background_tasks: list[asyncio.Task[object]] = []

    winner: dict[str, ConversationData] = {}

    async def _mock_get_or_create(**kwargs):
        get_or_create_calls["count"] += 1
        winner["conversation"] = _conversation_stub(
            "conv_winner_chat", agent_id=kwargs["agent_id"], origin_type=kwargs["origin_type"]
        )
        return winner["conversation"], False

    async def _mock_get_conversation(_conversation_id: str, **_kwargs):
        return winner["conversation"]

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_generate_title_background(
        _conversation_id: str, _user_message: str, *, user_seq: int, budget_context
    ):
        _ = budget_context
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_get_conversation_part(part_id: str, **_kwargs):
        # The winner's freshly persisted user message, with no run row yet: replay reports it as running.
        for part in user_parts:
            if part["part_id"] == part_id:
                return types.SimpleNamespace(
                    id=part_id, conversation_id=part["conversation_id"], started_at=utc_now_naive()
                )
        return None

    def _run_background(coro, *, description, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    async def deterministic_run(self, input: str, **kwargs):
        call_id = kwargs.get("call_id") or "agent_chat_test_call"
        root_call_id = kwargs.get("root_call_id") or call_id
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=root_call_id,
            stream=kwargs.get("stream", False),
            verbose=kwargs.get("verbose", False),
            conversation_id=kwargs.get("conversation_id"),
            message_id=kwargs.get("message_id"),
            conversation_history=kwargs.get("conversation_history") or [],
            initial_seq=kwargs.get("initial_seq"),
        )

        yield Event.start(
            call_id=call_id,
            name=self.name,
            role=self.role,
            input=input,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )
        metrics = ExecutionMetrics(duration=0.0, success=True, custom_metrics=context.get_custom_metrics())
        yield Event.end(
            call_id=call_id,
            result={"ok": True},
            metrics=metrics,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    master.run = types.MethodType(deterministic_run, master)

    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "get_or_create_conversation_by_origin",
        _mock_get_or_create,
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "find_conversation_by_origin",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "generate_title_background", _mock_generate_title_background)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part)
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation_part", _mock_get_conversation_part)
    monkeypatch.setattr(execution_endpoints.ConversationService, "list_runs", AsyncMock(return_value=[]))
    monkeypatch.setattr(execution_endpoints, "fire_and_forget", _run_background)
    monkeypatch.setattr(
        "framework.agents.history_rebuilder.rebuild",
        AsyncMock(return_value=[]),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hello",
            "message_id": "m_chat_race",
            "stream": False,
            "verbose": False,
            "origin_type": "system_chat",
            "origin_id": "2026-05-12",
            "origin_metadata": {"surface": "day_at_a_glance"},
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["conversation_id"] == "conv_winner_chat"
    assert data["message_id"] == "m_chat_race"
    assert data["events"] == []
    assert data["in_progress"] is True
    assert data["run_status"] == "running"
    assert get_or_create_calls["count"] == 1
    assert len(user_parts) == 1
    assert user_parts[0]["conversation_id"] == "conv_winner_chat"
    assert user_parts[0]["part_id"] == "m_chat_race"
    await asyncio.gather(*background_tasks)


@pytest.mark.asyncio
async def test_chat_refuses_corrupt_history_before_provider_dispatch(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="chat history integrity refusal test")
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=agent_id)

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_generate_title_background(
        _conversation_id: str, _user_message: str, *, user_seq: int, budget_context
    ):
        _ = budget_context
        return None

    async def _noop_add_user_message_part(*_args, **_kwargs):
        return None

    forbidden_run = Mock(side_effect=AssertionError("Corrupt history must not reach the provider"))
    master.run = forbidden_run

    rebuild_mock = AsyncMock(
        side_effect=ValueError(
            "Invariant violation while rebuilding history: assistant tool calls missing tool results ['t1']",
        ),
    )

    monkeypatch.setattr(
        "framework.agents.history_rebuilder.rebuild",
        rebuild_mock,
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "generate_title_background", _mock_generate_title_background)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "use history",
            "conversation_id": "c_hist_integrity",
            "message_id": "m_hist_integrity",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "agent_chat_failed",
        "message": "Internal error",
        "detail": "Internal error",
        "details": None,
        "request_id": resp.headers["X-Request-ID"],
    }
    rebuild_mock.assert_awaited_once_with(
        "c_hist_integrity",
        parent_call_id=None,
        min_seq=None,
        conversation=ANY,
    )
    forbidden_run.assert_not_called()


@pytest.mark.asyncio
async def test_chat_uses_canonical_db_history_for_agent_context(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="chat canonical history source test")
    agent_id = test_registry.register(master)

    captured_history: list[dict[str, object]] = []
    canonical_history = [
        {"role": "user", "content": "Find the ACME account owner."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_lookup_owner",
                    "type": "function",
                    "function": {"name": "lookup_owner", "arguments": '{"account":"ACME"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_lookup_owner",
            "name": "lookup_owner",
            "content": '{"owner":"Jane Doe"}',
        },
        {"role": "assistant", "content": "The ACME account owner is Jane Doe."},
    ]

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=agent_id)

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_generate_title_background(
        _conversation_id: str, _user_message: str, *, user_seq: int, budget_context
    ):
        _ = budget_context
        return None

    async def _noop_add_user_message_part(*_args, **_kwargs):
        return None

    async def deterministic_run(self, input: str, **kwargs):
        nonlocal captured_history
        call_id = kwargs.get("call_id") or "agent_history_source_test_call"
        root_call_id = kwargs.get("root_call_id") or call_id
        captured_history = list(kwargs.get("conversation_history") or [])
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=root_call_id,
            stream=kwargs.get("stream", False),
            verbose=kwargs.get("verbose", False),
            conversation_id=kwargs.get("conversation_id"),
            message_id=kwargs.get("message_id"),
            conversation_history=captured_history,
            initial_seq=kwargs.get("initial_seq"),
        )

        yield Event.start(
            call_id=call_id,
            name=self.name,
            role=self.role,
            input=input,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )
        metrics = ExecutionMetrics(duration=0.0, success=True, custom_metrics=context.get_custom_metrics())
        yield Event.end(
            call_id=call_id,
            result={"ok": True},
            metrics=metrics,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    master.run = types.MethodType(deterministic_run, master)

    for _i, _msg in enumerate(canonical_history):
        _msg[SEQ_KEY] = _i + 1
    rebuild_mock = AsyncMock(return_value=canonical_history)
    monkeypatch.setattr(
        "framework.agents.history_rebuilder.rebuild",
        rebuild_mock,
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "generate_title_background", _mock_generate_title_background)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "Use previous owner lookup and draft an email.",
            "conversation_id": "c_hist_source",
            "message_id": "m_hist_source",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    rebuild_mock.assert_awaited_once_with(
        "c_hist_source",
        parent_call_id=None,
        min_seq=None,
        conversation=ANY,
    )
    assert captured_history == canonical_history


@pytest.mark.asyncio
async def test_chat_uses_canonical_history_verbatim_for_structured_content(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="chat canonical structured history test")
    agent_id = test_registry.register(master)

    captured_history: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=agent_id)

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_generate_title_background(
        _conversation_id: str, _user_message: str, *, user_seq: int, budget_context
    ):
        _ = budget_context
        return None

    async def _noop_add_user_message_part(*_args, **_kwargs):
        return None

    async def deterministic_run(self, input: str, **kwargs):
        nonlocal captured_history
        call_id = kwargs.get("call_id") or "agent_client_history_passthrough_test_call"
        root_call_id = kwargs.get("root_call_id") or call_id
        captured_history = list(kwargs.get("conversation_history") or [])
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=root_call_id,
            stream=kwargs.get("stream", False),
            verbose=kwargs.get("verbose", False),
            conversation_id=kwargs.get("conversation_id"),
            message_id=kwargs.get("message_id"),
            conversation_history=captured_history,
            initial_seq=kwargs.get("initial_seq"),
        )

        yield Event.start(
            call_id=call_id,
            name=self.name,
            role=self.role,
            input=input,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )
        metrics = ExecutionMetrics(duration=0.0, success=True, custom_metrics=context.get_custom_metrics())
        yield Event.end(
            call_id=call_id,
            result={"ok": True},
            metrics=metrics,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    master.run = types.MethodType(deterministic_run, master)

    canonical_history = [
        {
            "role": "system",
            "content": [{"type": "text", "text": "Follow account communication policy."}],
        },
        {"role": "user", "content": [{"type": "text", "text": "Who owns ACME?"}]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_lookup_owner",
                    "type": "function",
                    "function": {"name": "lookup_owner", "arguments": '{"account":"ACME"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_lookup_owner",
            "name": "lookup_owner",
            "content": {"owner": "Jane Doe"},
        },
        {"role": "assistant", "content": "The ACME owner is Jane Doe."},
    ]
    for _i, _msg in enumerate(canonical_history):
        _msg[SEQ_KEY] = _i + 1
    rebuild_mock = AsyncMock(return_value=canonical_history)
    monkeypatch.setattr(
        "framework.agents.history_rebuilder.rebuild",
        rebuild_mock,
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "generate_title_background", _mock_generate_title_background)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "Draft an email to the owner.",
            "conversation_id": "c_client_hist_passthrough",
            "message_id": "m_client_hist_passthrough",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    rebuild_mock.assert_awaited_once_with(
        "c_client_hist_passthrough",
        parent_call_id=None,
        min_seq=None,
        conversation=ANY,
    )
    assert captured_history == canonical_history


@pytest.mark.asyncio
async def test_chat_rejects_removed_conversation_history_field(test_registry):
    master = Agent(name="MainAgent", description="chat removed field rejection test")
    agent_id = test_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hello",
            "conversation_id": "c_removed_hist",
            "message_id": "m_removed_hist",
            "conversation_history": [{"role": "user", "content": "removed-field"}],
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 422
    errors = resp.json()["details"]["errors"]
    assert any("conversation_history" in error["loc"] for error in errors)


@pytest.mark.asyncio
async def test_subagent_run_rejects_removed_reset_conversation_history_field(test_registry):
    master = Agent(name="MainAgent", description="sub-agent removed field rejection test")
    agent_id = test_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "run",
            "conversation_id": "c_removed_reset",
            "message_id": "m_removed_reset",
            "reset_conversation_history": True,
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/sub-agents/Mini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 422
    errors = resp.json()["details"]["errors"]
    assert any("reset_conversation_history" in error["loc"] for error in errors)


@pytest.mark.asyncio
async def test_chat_non_stream_includes_background_task_handles(test_registry, monkeypatch):
    master = Agent(name="MainAgent", description="chat background task handle test")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str, **_kwargs):
        return _conversation_stub(conversation_id, agent_id=agent_id)

    async def _mock_require_conversation_access(_conversation_id: str, _user_id: str, **_kwargs):
        return None

    async def _mock_generate_title_background(
        _conversation_id: str, _user_message: str, *, user_seq: int, budget_context
    ):
        _ = budget_context
        return None

    async def _noop_add_user_message_part(*_args, **_kwargs):
        return None

    async def _noop_exec_service(*_args, **_kwargs):
        return None

    async def _mock_get_sub_agent_history(*_args, **_kwargs):
        return [], []

    async def _mock_get_status(*_args, **_kwargs):
        return {"status": "running"}

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "generate_title_background", _mock_generate_title_background)
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        _noop_exec_service,
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_delegated_query",
        _noop_exec_service,
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.complete_execution_part",
        _noop_exec_service,
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
        _mock_get_sub_agent_history,
    )
    monkeypatch.setattr("framework.agents.tool_executor.get_status", _mock_get_status)
    monkeypatch.setattr(
        "framework.agents.history_rebuilder.rebuild",
        AsyncMock(return_value=[]),
    )

    async def deterministic_run(self, input: str, **kwargs):
        call_id = kwargs.get("call_id") or "agent_test_call"
        root_call_id = kwargs.get("root_call_id") or call_id
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=root_call_id,
            stream=kwargs.get("stream", False),
            verbose=kwargs.get("verbose", False),
            conversation_id=kwargs.get("conversation_id"),
            message_id=kwargs.get("message_id"),
            conversation_history=kwargs.get("conversation_history") or [],
            initial_seq=kwargs.get("initial_seq"),
        )

        yield Event.start(
            call_id=call_id,
            name=self.name,
            role=self.role,
            input=input,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

        executor = ToolExecutor(
            tool_manager=self.tool_manager,
            memory_manager=self.memory_manager,
            agent_name=self.name,
        )
        tool_calls = [
            {
                "id": "call_background_handle_test",
                "type": "function",
                "function": {
                    "name": "Mini",
                    "arguments": '{"message":"run in background","blocking":false}',
                },
            }
        ]
        async for _ in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="",
        ):
            pass

        metrics = ExecutionMetrics(duration=0.0, success=True, custom_metrics=context.get_custom_metrics())
        yield Event.end(
            call_id=call_id,
            result={"ok": True},
            metrics=metrics,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    master.run = types.MethodType(deterministic_run, master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "kick off background sub-agent",
            "conversation_id": "chat_c1",
            "message_id": "chat_m1",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/api/v1/agents/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
        assert resp.status_code == 200
        data = resp.json()
        end = next((e for e in data.get("events", []) if e.get("type") == "end"), None)
        assert end is not None
        custom_metrics = (end.get("content") or {}).get("custom_metrics") or {}
        background_tasks = custom_metrics.get("background_tasks") or []
        assert len(background_tasks) >= 1
        first_task = background_tasks[0]
        assert first_task.get("mode") == "non_blocking"
        assert isinstance(first_task.get("task_id"), str) and first_task.get("task_id").startswith("sub_agent_")
        assert isinstance(first_task.get("tool_call_id"), str) and first_task.get("tool_call_id")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_direct_tool_http_rejects_installation_policy_before_side_effect(test_registry, stream):
    from framework.extensions import register_tool_runtime_policy
    from framework.extensions.contributions import extension_contribution_registry
    from framework.tools.tool import Tool

    calls = []

    def restricted_tool() -> dict:
        calls.append("executed")
        return {"ok": True}

    master = Agent(name="MainAgent", description="installation restriction")
    master.register_tool(Tool(name="restricted_tool", description="fixture", func=restricted_tool))
    agent_id = test_registry.register(master)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_tool_runtime_policy("test.http", disabled_tools={"restricted_tool"})
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/agents/{agent_id}/tools/restricted_tool/run",
                json={"arguments": {}, "conversation_id": "c-policy", "message_id": "m-policy", "stream": stream},
                headers={"Authorization": "Bearer test-token"},
            )
        assert calls == []
        assert response.status_code == 403
        body = response.json()
        assert body["code"] == "tool_runtime_disabled"
        assert body["detail"] == {
            "error_type": "TOOL_DISABLED_BY_POLICY",
            "message": "Tool 'restricted_tool' is disabled by installation policy.",
            "retryable": False,
        }
    finally:
        extension_contribution_registry.restore(snapshot)


@pytest.mark.asyncio
async def test_direct_subagent_retry_flag_refuses_before_any_admission(test_registry, monkeypatch):
    """Wire-only gate; the genuine owner/PG proof lives in the lifecycle integration flow."""
    admission = AsyncMock(side_effect=AssertionError("Unsupported retry cannot persist input"))
    prepare = AsyncMock(side_effect=AssertionError("Unsupported retry cannot prepare generated work"))
    monkeypatch.setattr(sub_agent_start_service, "admit_agent_chat_input", admission)
    monkeypatch.setattr(sub_agent_start_service, "prepare_agent_chat_run", prepare)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agents/parent/sub-agents/child/run",
            headers={"Authorization": "Bearer test-token"},
            json={
                "message": "Retry",
                "message_id": "retry-message",
                "conversation_id": "retry-conversation",
                "retry_failed_turn": True,
                "stream": False,
            },
        )
    assert response.status_code == 422
    assert "chat endpoint" in response.json()["detail"]
    admission.assert_not_awaited()
    prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "sub_agent"])
async def test_normal_lab_dispatch_requires_durable_claim_before_run_admission(test_registry, monkeypatch, kind):
    from app.endpoints import agent_lab_dispatch

    master = Agent(name="MainAgent", description="Lab dispatch boundary")
    parent_id = test_registry.register(master)
    master._db_agent_id = parent_id
    sub = SeqCapturingSubAgent()
    sub._db_agent_id = "lab-sub-agent"
    master.register_sub_agent(sub)

    async def get_sub_agent(identifier):
        return sub if identifier == sub.name else None

    master.get_sub_agent = get_sub_agent
    target_id = parent_id if kind == "agent" else sub._db_agent_id
    child = _conversation_stub(
        "lab-child",
        agent_id=target_id,
        origin_type="agent_lab",
        metadata={"agent_lab": {"experiment_id": "lab-session", "candidate_id": "slot"}},
    )
    parent = _conversation_stub(
        "lab-session",
        agent_id=parent_id,
        origin_type="agent_lab",
        metadata={
            "agent_lab": {
                "candidates": [
                    {
                        "id": "slot",
                        "kind": kind,
                        "agent_id": target_id,
                        "parent_agent_id": parent_id if kind == "sub_agent" else None,
                        "name": "ConfiguredAgent",
                        "display_name": "Configured Agent",
                        "conversation_id": "lab-child",
                    }
                ]
            }
        },
    )
    part = ConversationPartData(
        id="lab-message",
        conversation_id="lab-session",
        part_type="system_event",
        seq=1,
        content="Compare the evidence",
        extra_metadata={
            agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT,
            "responses": [
                {"candidate_id": "slot", "message_id": "lab-lane-message", "runtime_overrides": {"temperature": 0.2}}
            ],
        },
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", AsyncMock(return_value=child))
    monkeypatch.setattr(agent_lab_sessions, "require_writable_agent_lab_conversation", AsyncMock())
    monkeypatch.setattr(
        agent_lab_dispatch,
        "ConversationService",
        types.SimpleNamespace(
            get_conversation=AsyncMock(return_value=parent), get_conversation_parts=AsyncMock(return_value=[part])
        ),
    )
    admit = AsyncMock(side_effect=AssertionError("An altered Lab lane must never admit a run"))
    monkeypatch.setattr(execution_endpoints.agent_chat_runtime, "start_conversation_run", admit)
    path = (
        f"/api/v1/agents/{parent_id}/chat"
        if kind == "agent"
        else f"/api/v1/agents/{parent_id}/sub-agents/{sub.name}/run"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            path,
            json={
                "conversation_id": "lab-child",
                "message_id": "lab-lane-message",
                "message": "Compare the evidence",
                "temperature": 0.9,
                "origin_type": "agent_lab",
                "stream": False,
            },
            headers={"Authorization": "Bearer test-token"},
        )
    assert response.status_code == 409, response.text
    detail = "Agent Lab runs must use the session's durable Start or Retry action."
    error = response.json()
    assert error["code"] == "agent_lab_dispatch_conflict"
    assert error["detail"] == error["message"] == detail
    assert isinstance(error["request_id"], str) and error["request_id"]
    admit.assert_not_awaited()
