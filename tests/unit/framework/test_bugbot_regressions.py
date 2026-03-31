import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.models.enums import ExecutionType
from framework.models.executable import USER_INTERACTION_EVENT_TYPES, Event, EventType, Executable
from framework.prompts.registry import get_agent_blocks
from framework.services import question_manager as question_manager_module

pytestmark = [
    pytest.mark.unit,
]


class _UserContextProbeExecutable(Executable):
    @property
    def role(self):
        return ExecutionType.TOOL

    async def _do(self, input, context, **kwargs):  # type: ignore[override]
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


def test_question_manager_singleton_is_thread_safe(reset_question_manager_singleton):
    def _get_manager(_: int):
        return question_manager_module.get_question_manager()

    with ThreadPoolExecutor(max_workers=8) as pool:
        managers = list(pool.map(_get_manager, range(32)))

    assert len({id(manager) for manager in managers}) == 1


def test_question_manager_warns_for_multi_worker_config(
    reset_question_manager_singleton,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("UVICORN_WORKERS", "2")
    question_manager_module.get_question_manager()
    assert question_manager_module._question_manager_multi_worker_warning_emitted is True


@pytest.mark.asyncio
async def test_question_manager_is_scoped_per_event_loop(reset_question_manager_singleton):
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


def test_salesforce_available_skills_is_registered_for_runtime_injection():
    from agents import research_agent as research_agent_module
    from agents import salesforce_agent as salesforce_agent_module

    assert "available_skills" in get_agent_blocks("SalesforceAgent")
    assert "available_skills" not in salesforce_agent_module._salesforce_base_blocks
    assert "available_skills" in salesforce_agent_module.SalesforceAgent.runtime_prompt_block_builders
    assert "<datetime>" not in salesforce_agent_module.SALESFORCE_PROMPT
    assert salesforce_agent_module._prompt_result.metadata.get("agent_name") == "SalesforceAgent"
    assert research_agent_module._prompt_result.metadata.get("agent_name") == "ResearchAgent"


def test_meetings_available_skills_is_registered_for_runtime_injection():
    from agents import meetings_agent as meetings_agent_module

    assert "available_skills" in get_agent_blocks("MeetingsAgent")
    assert "available_skills" not in meetings_agent_module._meetings_base_blocks
    assert "available_skills" in meetings_agent_module.MeetingsAgent.runtime_prompt_block_builders
    assert meetings_agent_module._prompt_result.metadata.get("agent_name") == "MeetingsAgent"


def test_emails_available_skills_is_registered_for_runtime_injection():
    from agents import emails_agent as emails_agent_module

    assert "available_skills" in get_agent_blocks("EmailsAgent")
    assert "available_skills" not in emails_agent_module._emails_base_blocks
    assert "available_skills" in emails_agent_module.EmailsAgent.runtime_prompt_block_builders
    assert emails_agent_module._prompt_result.metadata.get("agent_name") == "EmailsAgent"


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
    import sys
    import types
    from pathlib import Path

    import framework.tools.tool as tool_module
    from framework.services.tool_service import ToolService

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
        AsyncMock(return_value=SimpleNamespace(tool_id="tool_123")),
    )
    monkeypatch.setattr(tool_module, "Tool", _FakeTool)
    monkeypatch.setattr(
        management_endpoints,
        "global_tool_registry",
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
        agent_id="primary-agent",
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


def test_app_endpoints_package_imports_cleanly():
    import importlib
    import sys

    from framework.utils.event_collection import collect_events_to_json as collect_events_impl

    # Save module state before destructive reimport
    saved_modules = {k: v for k, v in sys.modules.items() if k == "app.endpoints" or k.startswith("app.endpoints.")}

    try:
        for module_name in list(saved_modules):
            sys.modules.pop(module_name, None)

        endpoints_module = importlib.import_module("app.endpoints")
        shared_module = importlib.import_module("app.endpoints.shared")

        assert hasattr(endpoints_module, "execution_router")
        assert hasattr(endpoints_module, "journey_webhook_router")
        assert shared_module.collect_events_to_json is collect_events_impl
    finally:
        # Restore original modules so later tests see the same module objects
        for module_name in list(sys.modules):
            if module_name == "app.endpoints" or module_name.startswith("app.endpoints."):
                sys.modules.pop(module_name, None)
        sys.modules.update(saved_modules)
