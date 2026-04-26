import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import ChatTurnResult
from framework.agents.agent import _stringify_user_input_for_capabilities
from framework.models.enums import ExecutionType
from framework.models.executable import USER_INTERACTION_EVENT_TYPES, Event, EventType, Executable
from framework.prompts.agent_blocks import get_agent_blocks
from framework.services import question_manager as question_manager_module

pytestmark = [
    pytest.mark.unit,
]


class _UserContextProbeExecutable(Executable):
    @property
    def role(self):
        return ExecutionType.TOOL

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.delta(call_id=context.call_id, content=context.user_id)


@pytest.fixture
def reset_question_manager_singleton(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(question_manager_module, "_question_manager", None)
    monkeypatch.setattr(
        question_manager_module,
        "_question_managers_by_loop",
        question_manager_module.WeakKeyDictionary(),
    )
    monkeypatch.setattr(
        question_manager_module,
        "_question_manager_multi_worker_warning_emitted",
        False,
    )
    for env_var in ("UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS"):
        monkeypatch.delenv(env_var, raising=False)


def test_question_manager_singleton_is_thread_safe(reset_question_manager_singleton):  # noqa: ARG001
    def _get_manager(_: int):
        return question_manager_module.get_question_manager()

    with ThreadPoolExecutor(max_workers=8) as pool:
        managers = list(pool.map(_get_manager, range(32)))

    assert len({id(manager) for manager in managers}) == 1


def test_question_manager_warns_for_multi_worker_config(
    reset_question_manager_singleton,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("UVICORN_WORKERS", "2")
    question_manager_module.get_question_manager()
    assert question_manager_module._question_manager_multi_worker_warning_emitted is True


@pytest.mark.asyncio
async def test_question_manager_is_scoped_per_event_loop(reset_question_manager_singleton):  # noqa: ARG001
    manager_in_primary_loop = question_manager_module.get_question_manager()

    def _get_manager_id_from_new_loop() -> int:
        async def _runner() -> int:
            return id(question_manager_module.get_question_manager())

        return asyncio.run(_runner())

    with ThreadPoolExecutor(max_workers=1) as pool:
        manager_id_in_other_loop = pool.submit(_get_manager_id_from_new_loop).result(timeout=10)

    assert manager_id_in_other_loop != id(manager_in_primary_loop)


def test_approval_escalated_event_type_is_backward_compatible():
    assert EventType("approval_escalated") == EventType.APPROVAL_ESCALATED
    assert EventType.APPROVAL_ESCALATED in USER_INTERACTION_EVENT_TYPES


def test_available_skills_is_session_tier_prompt_block():
    from framework.prompts.block_registry import prompt_block_registry

    reg = prompt_block_registry.get_block("available_skills")
    assert reg is not None
    assert reg.tier == "session"
    assert reg.builder is not None
    assert "available_skills" not in get_agent_blocks("RecordsAgent")
    assert "available_skills" not in get_agent_blocks("MeetingsAgent")
    assert "available_skills" not in get_agent_blocks("EmailsAgent")


@pytest.mark.asyncio
async def test_executable_run_propagates_user_id_into_context():
    probe = _UserContextProbeExecutable(name="user-context-probe")
    events = []
    async for event in probe.run("hello", stream=True, verbose=False, user_id="auth0|probe-user"):
        events.append(event)

    delta_events = [event for event in events if event.type == EventType.DELTA]
    assert delta_events
    assert delta_events[0].content == "auth0|probe-user"


def test_get_display_metadata_returns_copy():
    probe = _UserContextProbeExecutable(name="display-metadata-probe")

    first = probe.get_display_metadata()
    second = probe.get_display_metadata()

    assert first is not second

    first["show_in_timeline"] = False
    first["label"] = "mutated"

    third = probe.get_display_metadata()
    assert third["show_in_timeline"] is True
    assert third["label"] == "display-metadata-probe"


@pytest.mark.asyncio
async def test_register_tool_continues_after_target_assignment_failure(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    from framework.services.tool_service import ToolService
    import framework.tools.tool as tool_module

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)

    management_endpoints = importlib.import_module("app.endpoints.management")
    shared_endpoints = importlib.import_module("app.endpoints.shared")
    ToolRegistrationRequest = shared_endpoints.ToolRegistrationRequest

    class _FakeTool:
        def __init__(self, name: str, **_: object):
            self.name = name
            self._id = "runtime_tool_id"

        @property
        def id(self) -> str:
            return self._id

    class _FakeToolManager:
        def __init__(self):
            self._tools_by_id: dict[str, _FakeTool] = {}
            self._tools_by_name: dict[str, _FakeTool] = {}

        def get_tool_by_id(self, tool_id: str):
            return self._tools_by_id.get(tool_id)

        def get_tool(self, tool_name: str):
            return self._tools_by_name.get(tool_name)

    class _FakeAgent:
        def __init__(self, name: str):
            self.name = name
            self.tool_manager = _FakeToolManager()
            self.registered_tools: list[str] = []

        def register_tool(self, tool: _FakeTool) -> None:
            if (
                self.tool_manager.get_tool_by_id(tool.id) is not None
                or self.tool_manager.get_tool(tool.name) is not None
            ):
                raise ValueError("duplicate tool registration")
            self.tool_manager._tools_by_id[tool.id] = tool
            self.tool_manager._tools_by_name[tool.name] = tool
            self.registered_tools.append(tool.name)

    class _FakeDB:
        def __init__(self):
            self.assign_calls: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assign_calls.append((agent_id, tool_name))
            if agent_id == "target-bad-db":
                raise RuntimeError("db failure")
            return True

    class _FakeRegistry:
        def __init__(self, agents: dict[str, _FakeAgent]):
            self.agents = agents

        async def get_agent_by_id(self, agent_id: str):
            return self.agents.get(agent_id)

    primary_agent = _FakeAgent("primary")
    target_first = _FakeAgent("target-first")
    target_bad = _FakeAgent("target-bad")
    target_last = _FakeAgent("target-last")
    db = _FakeDB()
    registry = _FakeRegistry(
        {
            "target-first": target_first,
            "target-bad-db": target_bad,
            "target-last": target_last,
        }
    )
    invalidations: list[bool] = []

    monkeypatch.setattr(management_endpoints, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management_endpoints, "get_agent_by_id", AsyncMock(return_value=primary_agent))
    monkeypatch.setattr(management_endpoints, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(
        ToolService,
        "create_tool",
        AsyncMock(return_value=SimpleNamespace(id="tool_123")),
    )
    monkeypatch.setattr(tool_module, "Tool", _FakeTool)
    monkeypatch.setattr(
        management_endpoints,
        "tool_registry",
        SimpleNamespace(invalidate_tenant_state=lambda: invalidations.append(True)),
    )

    request = ToolRegistrationRequest(
        name="hello_tool",
        description="hello tool",
        function_code="def hello_tool() -> dict:\n    return {'ok': True}\n",
        target_agent_ids=["target-first", "target-bad-db", "target-last"],
    )

    result = await management_endpoints.register_tool(
        request=request,
        id="primary-agent",
        current_user=SimpleNamespace(auth0_user_id="auth0|tester"),
    )

    assert result["persisted"] is True
    assert db.assign_calls == [
        ("primary-agent", "hello_tool"),
        ("target-first", "hello_tool"),
        ("target-bad-db", "hello_tool"),
        ("target-last", "hello_tool"),
    ]
    assert primary_agent.registered_tools == ["hello_tool"]
    assert target_first.registered_tools == ["hello_tool"]
    assert target_bad.registered_tools == []
    assert target_last.registered_tools == ["hello_tool"]
    assert invalidations == [True]


def test_stringify_user_input_for_capabilities_extracts_text_parts():
    user_input = [
        {"type": "text", "text": "Please summarize this image"},
        {"type": "image_url", "image_url": {"url": "https://example.com/cat.png", "detail": "auto"}},
        {"type": "text", "text": "Focus on errors in the graph."},
    ]

    normalized = _stringify_user_input_for_capabilities(user_input)

    assert normalized == "Please summarize this image\n\nFocus on errors in the graph."


@pytest.mark.asyncio
async def test_agent_do_normalizes_multimodal_input_before_planning(monkeypatch: pytest.MonkeyPatch):
    from framework.agents.agent import Agent
    from framework.models.executable import ExecutionContext

    captured_queries: list[str] = []

    async def _fake_plan(self, query, *args, **kwargs):  # noqa: ANN001, ARG001
        captured_queries.append(query)
        if False:  # pragma: no cover - keeps this as an async generator
            yield None

    async def _fake_process_chat_turn(self, context, **kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="ok",
                tool_calls=[],
                reasoning="",
                content_start_seq=1,
                reasoning_start_seq=None,
            ),
        )

    agent = Agent(
        name="PlanningVisionAgent",
        llm_service=SimpleNamespace(),
        enable_planning=True,
    )

    async def _passthrough_history(history, **kwargs):  # noqa: ANN001, ARG001
        return history

    agent.memory_manager.manage_conversation_history = _passthrough_history
    monkeypatch.setattr(Agent, "plan", _fake_plan)
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)

    vision_input = [
        {"type": "text", "text": "Analyze this screenshot"},
        {"type": "image_url", "image_url": {"url": "https://example.com/image.png", "detail": "auto"}},
        {"type": "text", "text": "Call out any anomalies"},
    ]
    context = ExecutionContext(call_id="test_vision_planning", conversation_history=[])

    async for _ in agent._do(vision_input, context):
        pass

    assert captured_queries == ["Analyze this screenshot\n\nCall out any anomalies"]
