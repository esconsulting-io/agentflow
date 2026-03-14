import types
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError

# Mark all tests in this module as API tests
pytestmark = [pytest.mark.api, pytest.mark.sub_agents, pytest.mark.streaming]

from app.asgi import app
from app.endpoints import capabilities as capabilities_endpoints
from app.endpoints import execution as execution_endpoints
from app.endpoints.shared import set_agent_registry
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.models.executable import Event, ExecutionContext, ExecutionMetrics


class InMemoryAgentRegistry:
    def __init__(self) -> None:
        self._agents: dict[str, Agent] = {}
        self._counter = 0

    def register(self, agent: Agent) -> str:
        self._counter += 1
        agent_id = f"test-agent-{self._counter}"
        self._agents[agent_id] = agent
        return agent_id

    async def get_agent_by_id(self, agent_id: str, use_cache: bool = True) -> Agent | None:
        return self._agents.get(agent_id)


@pytest.fixture
def test_registry(monkeypatch):
    registry = InMemoryAgentRegistry()

    async def _mock_user():
        return Auth0User(
            auth0_user_id="auth0|test-user",
            email="test@example.com",
            tenant_name="test-tenant",
        )

    set_agent_registry(registry)
    app.dependency_overrides[get_current_user] = _mock_user

    class _MockSettingsService:
        async def get_settings(self, user_id: str):
            return {}

    async def _mock_get_settings_service():
        return _MockSettingsService()

    async def _mock_get_max_seq(conversation_id: str):
        return 0

    async def _mock_reserve_seq_block(conversation_id: str, block_size: int | None = None):
        return 0

    monkeypatch.setattr(execution_endpoints, "get_settings_service", _mock_get_settings_service)
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_max_seq", _mock_get_max_seq)
    monkeypatch.setattr(execution_endpoints.ConversationService, "reserve_seq_block", _mock_reserve_seq_block)
    try:
        yield registry
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        set_agent_registry(None)


class MinimalSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="Mini", description="Minimal")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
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

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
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

    def __init__(self):
        super().__init__(name="OverrideMini", description="Capture forwarded overrides")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        OverrideCapturingSubAgent.captured_kwargs = kwargs
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class NameOnlySalesforceSubAgent(SubAgent):
    captured_request_context: dict[str, object] | None = None

    def __init__(self):
        super().__init__(name="SalesforceAgent", description="Name-only Salesforce-like sub-agent")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        request_context = kwargs.get("request_context")
        if isinstance(request_context, dict):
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
    # Setup registry with a master agent and sub-agent
    master = Agent(name="MasterAgent", description="test")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    user_parts: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str):
        return None

    async def _mock_create_conversation(*args, **kwargs):
        return {"conversation_id": kwargs.get("conversation_id")}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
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
            "conversation_id": "c1",
            "message_id": "m1",
            "stream": False,
            "verbose": True,
        }
        resp = await ac.post(
            f"/agent/{agent_id}/subagents/Mini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "events" in data and isinstance(data["events"], list)
        # Should include an END event for the wrapper
        assert any(e.get("type") == "end" for e in data["events"])
        assert len(user_parts) == 1
        assert user_parts[0]["conversation_id"] == "c1"
        assert user_parts[0]["part_id"] == "m1"
        assert user_parts[0]["content"] == "hi"


@pytest.mark.asyncio
async def test_subagent_run_direct_creates_conversation_and_offsets_initial_seq(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="direct sub-agent create conversation path")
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

    async def _mock_get_conversation(conversation_id: str):
        return None

    async def _mock_create_conversation(**kwargs):
        created_conversations.append(kwargs)
        return {"conversation_id": kwargs.get("conversation_id")}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        access_checks.append((conversation_id, user_id))
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_seq_block(conversation_id: str, block_size: int | None = None):
        return 17

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "create_conversation", _mock_create_conversation
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_seq_block", _mock_reserve_seq_block
    )

    SeqCapturingSubAgent.seen_initial_seq = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hi",
            "conversation_id": "c_direct_create",
            "message_id": "m_direct_create",
            "stream": False,
            "verbose": True,
        }
        resp = await ac.post(
            f"/agent/{agent_id}/subagents/SeqMini/run",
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
    assert user_parts[0]["conversation_id"] == "c_direct_create"
    assert user_parts[0]["part_id"] == "m_direct_create"
    assert user_parts[0]["content"] == "hi"
    assert user_parts[0]["seq"] == 17

    assert SeqCapturingSubAgent.seen_initial_seq == 18


@pytest.mark.asyncio
async def test_subagent_run_direct_existing_conversation_checks_access_and_offsets_initial_seq(
    test_registry, monkeypatch
):
    master = Agent(name="MasterAgent", description="direct sub-agent existing conversation path")
    sub = SeqCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    user_parts: list[dict[str, object]] = []
    access_checks: list[tuple[str, str]] = []
    create_conversation_mock = AsyncMock(return_value=None)

    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        access_checks.append((conversation_id, user_id))
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_seq_block(conversation_id: str, block_size: int | None = None):
        return 88

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "create_conversation",
        create_conversation_mock,
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_seq_block", _mock_reserve_seq_block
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
            f"/agent/{agent_id}/subagents/SeqMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))

    create_conversation_mock.assert_not_called()
    assert access_checks == [("c_direct_existing", "auth0|test-user")]

    assert len(user_parts) == 1
    assert user_parts[0]["conversation_id"] == "c_direct_existing"
    assert user_parts[0]["part_id"] == "m_direct_existing"
    assert user_parts[0]["content"] == "hello again"
    assert user_parts[0]["seq"] == 88

    assert SeqCapturingSubAgent.seen_initial_seq == 89


@pytest.mark.asyncio
async def test_subagent_run_direct_handles_conversation_create_race(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="direct sub-agent race-safe conversation create")
    sub = SeqCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    get_calls = {"count": 0}
    create_calls = {"count": 0}
    user_parts: list[dict[str, object]] = []
    access_checks: list[tuple[str, str]] = []

    async def _mock_get_conversation(conversation_id: str):
        get_calls["count"] += 1
        if get_calls["count"] == 1:
            return None
        return {"conversation_id": conversation_id}

    async def _mock_create_conversation(**kwargs):
        create_calls["count"] += 1
        raise SQLAlchemyIntegrityError(
            "insert into conversations",
            {},
            Exception("duplicate key value violates unique constraint conversations_pkey"),
        )

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        access_checks.append((conversation_id, user_id))
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

    async def _mock_reserve_seq_block(conversation_id: str, block_size: int | None = None):
        return 42

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "create_conversation",
        _mock_create_conversation,
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_seq_block", _mock_reserve_seq_block
    )

    SeqCapturingSubAgent.seen_initial_seq = None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hello",
            "conversation_id": "c_direct_race",
            "message_id": "m_direct_race",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/agent/{agent_id}/subagents/SeqMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))

    assert create_calls["count"] == 1
    assert access_checks == [("c_direct_race", "auth0|test-user")]
    assert len(user_parts) == 1
    assert user_parts[0]["seq"] == 42
    assert SeqCapturingSubAgent.seen_initial_seq == 43


@pytest.mark.asyncio
async def test_subagent_run_direct_forwards_reasoning_effort_override(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="direct sub-agent forwards llm overrides")
    sub = OverrideCapturingSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_add_user_message_part(**kwargs):
        return None

    async def _mock_reserve_seq_block(conversation_id: str, block_size: int | None = None):
        return 11

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_seq_block", _mock_reserve_seq_block
    )

    OverrideCapturingSubAgent.captured_kwargs = {}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hi",
            "conversation_id": "c_override_forward",
            "message_id": "m_override_forward",
            "stream": False,
            "verbose": False,
            "max_tokens_override": 321,
            "top_p_override": 0.55,
            "frequency_penalty_override": 0.1,
            "presence_penalty_override": -0.2,
            "reasoning_effort": "medium",
        }
        resp = await ac.post(
            f"/agent/{agent_id}/subagents/OverrideMini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert OverrideCapturingSubAgent.captured_kwargs.get("max_tokens_override") == 321
    assert OverrideCapturingSubAgent.captured_kwargs.get("top_p_override") == 0.55
    assert OverrideCapturingSubAgent.captured_kwargs.get("frequency_penalty_override") == 0.1
    assert OverrideCapturingSubAgent.captured_kwargs.get("presence_penalty_override") == -0.2
    assert OverrideCapturingSubAgent.captured_kwargs.get("reasoning_effort") == "medium"


@pytest.mark.asyncio
async def test_subagent_run_direct_does_not_branch_on_salesforce_name(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="direct sub-agent should not special-case by name")
    sub = NameOnlySalesforceSubAgent()
    master.register_sub_agent(sub)

    async def _get_sub_agent(subagent_id: str):
        if subagent_id in {sub.id, sub.name}:
            return sub
        return None

    master.get_sub_agent = _get_sub_agent  # type: ignore[method-assign]
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_add_user_message_part(**kwargs):
        return None

    async def _mock_reserve_seq_block(conversation_id: str, block_size: int | None = None):
        return 0

    sfdc_context_call = AsyncMock(side_effect=AssertionError("Endpoint must not name-branch Salesforce context"))

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part
    )
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "reserve_seq_block", _mock_reserve_seq_block
    )
    monkeypatch.setattr(execution_endpoints, "build_sfdc_user_context_block", sfdc_context_call)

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
            f"/agent/{agent_id}/subagents/SalesforceAgent/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert sfdc_context_call.await_count == 0
    request_context = NameOnlySalesforceSubAgent.captured_request_context or {}
    assert "salesforce_context" not in request_context
    assert "salesforce_defaults" not in request_context


@pytest.mark.asyncio
async def test_tool_run_aggregated_events_returns_events_key(test_registry):
    # Reuse same agent; register a trivial tool that returns a dict
    from framework.tools.tool import Tool

    def simple_tool(x: int = 1) -> dict:
        return {"x": x}

    master = Agent(name="MasterAgent", description="test2")
    t = Tool(name="simple_tool", description="d", func=simple_tool)
    master.register_tool(t)
    agent_id = test_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "arguments": {"x": 7},
            "conversation_id": "c2",
            "message_id": "m2",
            "stream": False,
        }
        resp = await ac.post(
            f"/agent/{agent_id}/tools/simple_tool/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "events" in data and isinstance(data["events"], list)
        # Ensure an end event exists and carries result JSON
        end = next((e for e in data["events"] if e.get("type") == "end"), None)
        assert end is not None
        assert isinstance(end.get("content"), dict)
        assert "result" in end["content"]


@pytest.mark.asyncio
async def test_chat_handles_conversation_create_race(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="chat race-safe conversation create")
    agent_id = test_registry.register(master)

    get_calls = {"count": 0}
    create_calls = {"count": 0}
    access_checks: list[tuple[str, str]] = []
    user_parts: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str):
        get_calls["count"] += 1
        if get_calls["count"] == 1:
            return None
        return {"conversation_id": conversation_id}

    async def _mock_create_conversation(**kwargs):
        create_calls["count"] += 1
        raise SQLAlchemyIntegrityError(
            "insert into conversations",
            {},
            Exception("duplicate key value violates unique constraint conversations_pkey"),
        )

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        access_checks.append((conversation_id, user_id))
        return None

    async def _mock_sfdc_context_block():
        return None

    async def _mock_generate_title_background(conversation_id: str, user_message: str):
        return None

    async def _mock_add_user_message_part(**kwargs):
        user_parts.append(kwargs)
        return None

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

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService,
        "create_conversation",
        _mock_create_conversation,
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "build_sfdc_user_context_block", _mock_sfdc_context_block)
    monkeypatch.setattr(execution_endpoints, "_generate_title_background", _mock_generate_title_background)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _mock_add_user_message_part
    )
    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        AsyncMock(return_value=([], [])),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hello",
            "conversation_id": "c_chat_race",
            "message_id": "m_chat_race",
            "stream": False,
            "verbose": False,
        }
        resp = await ac.post(
            f"/agent/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))
    assert create_calls["count"] == 1
    assert access_checks == [("c_chat_race", "auth0|test-user")]
    assert len(user_parts) == 1
    assert user_parts[0]["conversation_id"] == "c_chat_race"
    assert user_parts[0]["part_id"] == "m_chat_race"


@pytest.mark.asyncio
async def test_chat_continues_when_history_rebuild_integrity_fails(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="chat history integrity fallback test")
    agent_id = test_registry.register(master)

    captured_history: list[dict[str, object]] = []

    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_sfdc_context_block():
        return None

    async def _mock_generate_title_background(conversation_id: str, user_message: str):
        return None

    async def _noop_add_user_message_part(*args, **kwargs):
        return None

    async def deterministic_run(self, input: str, **kwargs):
        nonlocal captured_history
        call_id = kwargs.get("call_id") or "agent_history_integrity_test_call"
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

    rebuild_mock = AsyncMock(
        side_effect=ValueError(
            "Invariant violation while rebuilding history: assistant tool calls missing tool results ['t1']",
        ),
    )

    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        rebuild_mock,
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "build_sfdc_user_context_block", _mock_sfdc_context_block)
    monkeypatch.setattr(execution_endpoints, "_generate_title_background", _mock_generate_title_background)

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
            f"/agent/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert any(e.get("type") == "end" for e in data.get("events", []))
    rebuild_mock.assert_awaited_once_with(
        "c_hist_integrity",
        parent_call_id=None,
        include_seq_map=True,
    )
    assert captured_history == []


@pytest.mark.asyncio
async def test_chat_uses_canonical_db_history_for_agent_context(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="chat canonical history source test")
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
    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_sfdc_context_block():
        return None

    async def _mock_generate_title_background(conversation_id: str, user_message: str):
        return None

    async def _noop_add_user_message_part(*args, **kwargs):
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

    rebuild_mock = AsyncMock(
        return_value=(canonical_history, [i + 1 for i in range(len(canonical_history))]),
    )
    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        rebuild_mock,
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "build_sfdc_user_context_block", _mock_sfdc_context_block)
    monkeypatch.setattr(execution_endpoints, "_generate_title_background", _mock_generate_title_background)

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
            f"/agent/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    rebuild_mock.assert_awaited_once_with(
        "c_hist_source",
        parent_call_id=None,
        include_seq_map=True,
    )
    assert captured_history == canonical_history


@pytest.mark.asyncio
async def test_chat_uses_canonical_history_verbatim_for_structured_content(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="chat canonical structured history test")
    agent_id = test_registry.register(master)

    captured_history: list[dict[str, object]] = []
    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_sfdc_context_block():
        return None

    async def _mock_generate_title_background(conversation_id: str, user_message: str):
        return None

    async def _noop_add_user_message_part(*args, **kwargs):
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
    rebuild_mock = AsyncMock(
        return_value=(canonical_history, [i + 1 for i in range(len(canonical_history))]),
    )
    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        rebuild_mock,
    )
    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "build_sfdc_user_context_block", _mock_sfdc_context_block)
    monkeypatch.setattr(execution_endpoints, "_generate_title_background", _mock_generate_title_background)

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
            f"/agent/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    rebuild_mock.assert_awaited_once_with(
        "c_client_hist_passthrough",
        parent_call_id=None,
        include_seq_map=True,
    )
    assert captured_history == canonical_history


@pytest.mark.asyncio
async def test_chat_rejects_removed_conversation_history_field(test_registry):
    master = Agent(name="MasterAgent", description="chat removed field rejection test")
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
            f"/agent/{agent_id}/chat",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 422
    detail = resp.json().get("detail", [])
    assert any("conversation_history" in str(item) for item in detail)


@pytest.mark.asyncio
async def test_capability_retrieve_rejects_removed_conversation_history_field(test_registry):
    master = Agent(name="MasterAgent", description="capability removed field rejection test")
    agent_id = test_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "query": "find relevant docs",
            "conversation_history": [{"role": "user", "content": "removed-field"}],
        }
        resp = await ac.post(
            f"/agent/{agent_id}/capability/retrieve",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 422
    detail = resp.json().get("detail", [])
    assert any("conversation_history" in str(item) for item in detail)


@pytest.mark.asyncio
async def test_capability_retrieve_uses_canonical_conversation_history(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="capability history test")
    master.config.enable_retrieval = True
    agent_id = test_registry.register(master)

    canonical_history = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prior"},
    ]
    captured_history: list[dict[str, object]] | None = None
    require_access_calls: list[tuple[str, str]] = []

    async def _mock_rebuild(conversation_id: str, parent_call_id=None):
        assert parent_call_id is None
        assert conversation_id == "cap_conv_1"
        return canonical_history

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        require_access_calls.append((conversation_id, user_id))
        return None

    async def _mock_retrieve(*, query: str, conversation_history=None, **kwargs):
        nonlocal captured_history
        captured_history = conversation_history
        yield Event.delta(
            call_id=kwargs.get("call_id") or "retrieve_test",
            content={"result": {"ok": True, "query": query}},
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_mock_rebuild))
    monkeypatch.setattr(
        capabilities_endpoints,
        "require_conversation_access",
        _mock_require_conversation_access,
    )
    monkeypatch.setattr(master, "retrieve", _mock_retrieve)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "query": "find relevant docs",
            "conversation_id": "cap_conv_1",
        }
        resp = await ac.post(
            f"/agent/{agent_id}/capability/retrieve",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 200
    assert resp.json()["result"]["ok"] is True
    assert captured_history == canonical_history
    assert require_access_calls == [("cap_conv_1", "auth0|test-user")]


@pytest.mark.asyncio
async def test_subagent_run_rejects_removed_reset_conversation_history_field(test_registry):
    master = Agent(name="MasterAgent", description="sub-agent removed field rejection test")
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
            f"/agent/{agent_id}/subagents/Mini/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )

    assert resp.status_code == 422
    detail = resp.json().get("detail", [])
    assert any("reset_conversation_history" in str(item) for item in detail)


@pytest.mark.asyncio
async def test_chat_non_stream_includes_background_task_handles(test_registry, monkeypatch):
    master = Agent(name="MasterAgent", description="chat background task handle test")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    agent_id = test_registry.register(master)

    async def _mock_get_conversation(conversation_id: str):
        return {"conversation_id": conversation_id}

    async def _mock_require_conversation_access(conversation_id: str, user_id: str):
        return None

    async def _mock_sfdc_context_block():
        return None

    async def _mock_generate_title_background(conversation_id: str, user_message: str):
        return None

    async def _noop_add_user_message_part(*args, **kwargs):
        return None

    async def _noop_exec_service(*args, **kwargs):
        return None

    async def _mock_get_sub_agent_history(*args, **kwargs):
        return []

    async def _mock_get_status(*args, **kwargs):
        return {"status": "running"}

    monkeypatch.setattr(execution_endpoints.ConversationService, "get_conversation", _mock_get_conversation)
    monkeypatch.setattr(
        execution_endpoints.ConversationService, "add_user_message_part", _noop_add_user_message_part
    )
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _mock_require_conversation_access)
    monkeypatch.setattr(execution_endpoints, "build_sfdc_user_context_block", _mock_sfdc_context_block)
    monkeypatch.setattr(execution_endpoints, "_generate_title_background", _mock_generate_title_background)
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
        "framework.agents.tool_executor.ConversationService.get_sub_agent_history",
        _mock_get_sub_agent_history,
    )
    monkeypatch.setattr("framework.agents.tool_executor.get_status", _mock_get_status)
    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        AsyncMock(return_value=([], [])),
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
            sub_agents=self._sub_agents,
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
            f"/agent/{agent_id}/chat",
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
