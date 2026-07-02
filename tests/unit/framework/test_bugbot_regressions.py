import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.models.enums import ExecutionType
from framework.models.executable import USER_INTERACTION_EVENT_TYPES, Event, EventType, Executable
from framework.prompts.agent_blocks import get_agent_blocks
from framework.registry import TenantToolState
from framework.services import question_manager as question_manager_module
from framework.tools.tool import Tool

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


def test_available_skills_is_dynamic_prompt_block():
    from framework.prompts.block_registry import prompt_block_registry

    reg = prompt_block_registry.get_block("available_skills")
    assert reg is not None
    assert reg.block_type == "dynamic"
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
    first["display_name"] = "mutated"

    third = probe.get_display_metadata()
    assert third["show_in_timeline"] is True
    assert third["display_name"] == "display-metadata-probe"


def test_tenant_tool_state_requires_active_assignment_for_user_tools():
    state = TenantToolState()
    user_tool = Tool(name="user_tool", description="user", func=lambda: "ok")
    state._user_tools[user_tool.name] = user_tool

    assert (
        state._resolve_effective_tools_for_agent(
            "MainAgent",
            code_tools={},
            decorator_targets_by_tool={},
        )
        == []
    )

    state._tenant_active_assignments[user_tool.name].add("MainAgent")
    assert state._resolve_effective_tools_for_agent(
        "MainAgent",
        code_tools={},
        decorator_targets_by_tool={},
    ) == [user_tool]


def test_tenant_tool_state_explicit_inactive_assignment_hides_code_tool():
    state = TenantToolState()
    code_tool = Tool(name="code_tool", description="code", func=lambda: "ok")
    state._tenant_disabled_assignments[code_tool.name].add("MainAgent")

    assert (
        state._resolve_effective_tools_for_agent(
            "MainAgent",
            code_tools={code_tool.name: code_tool},
            decorator_targets_by_tool={},
        )
        == []
    )


def test_global_registry_is_evictable_resolves_global_and_tenant_user_tools():
    """``GlobalToolRegistry.is_evictable`` must resolve both decorator-registered
    tools and the supplied tenant's loaded user tools so the hydration sweep
    can stub API-created tools registered with ``evictable=True``.
    """
    from framework.registry import GlobalToolRegistry

    registry = GlobalToolRegistry()

    # Decorator-registered global tool, evictable.
    global_tool = Tool(
        name="global_evictable_tool",
        description="global",
        func=lambda: "ok",
        evictable=True,
    )
    registry._tools_by_name[global_tool.name] = global_tool
    registry._tools_by_id[global_tool.id] = global_tool

    # API-created user tool, evictable, in tenant "tenant-xyz".
    user_tool = Tool(
        name="api_created_tool",
        description="user",
        func=lambda: "ok",
        evictable=True,
    )
    state = TenantToolState()
    state._user_tools[user_tool.name] = user_tool
    registry._tenant_states["tenant-xyz"] = state

    # Global tool: evictable regardless of tenant arg.
    assert registry.is_evictable("global_evictable_tool") is True
    assert registry.is_evictable("global_evictable_tool", tenant_id="tenant-xyz") is True

    # User tool: only evictable when its tenant is supplied.
    assert registry.is_evictable("api_created_tool") is False
    assert registry.is_evictable("api_created_tool", tenant_id="tenant-xyz") is True
    assert registry.is_evictable("api_created_tool", tenant_id="tenant-other") is False

    # Unknown name: False.
    assert registry.is_evictable("does_not_exist", tenant_id="tenant-xyz") is False


def test_global_registry_is_evictable_respects_evictable_flag():
    """Tools without ``evictable=True`` must return False even when resolved."""
    from framework.registry import GlobalToolRegistry

    registry = GlobalToolRegistry()

    non_evictable_global = Tool(
        name="non_evictable_global",
        description="global",
        func=lambda: "ok",
        evictable=False,
    )
    registry._tools_by_name[non_evictable_global.name] = non_evictable_global
    registry._tools_by_id[non_evictable_global.id] = non_evictable_global

    non_evictable_user = Tool(
        name="non_evictable_user",
        description="user",
        func=lambda: "ok",
        evictable=False,
    )
    state = TenantToolState()
    state._user_tools[non_evictable_user.name] = non_evictable_user
    registry._tenant_states["tenant-xyz"] = state

    assert registry.is_evictable("non_evictable_global") is False
    assert registry.is_evictable("non_evictable_user", tenant_id="tenant-xyz") is False


@pytest.mark.asyncio
async def test_register_tool_rejects_missing_target_agent_before_create(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    from fastapi import HTTPException

    from framework.services.tool_service import ToolData, ToolService
    import framework.tools.tool as tool_module

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)

    management_endpoints = importlib.import_module("app.endpoints.management")
    shared_endpoints = importlib.import_module("app.endpoints.shared")
    ToolRegistrationRequest = shared_endpoints.ToolRegistrationRequest

    class _FakeTool:
        def __init__(self, name: str, **kwargs: object):
            self.name = name
            self._id = "runtime_tool_id"
            self.kwargs = kwargs
            self.auth = None
            self.supports_async = False

        @property
        def id(self) -> str:
            return self._id

    class _FakeToolManager:
        def get_tool_by_id(self, _tool_id: str):
            return None

        def get_tool(self, _tool_name: str):
            return None

    class _FakeAgent:
        def __init__(self, name: str):
            self.name = name
            self.tool_manager = _FakeToolManager()
            self.registered_tools: list[str] = []

        def register_tool(self, tool: _FakeTool) -> None:
            self.registered_tools.append(tool.name)

    class _FakeDB:
        def __init__(self):
            self.assign_calls: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assign_calls.append((agent_id, tool_name))
            return True

    primary_agent = _FakeAgent("primary")
    target_first = _FakeAgent("target-first")
    db = _FakeDB()

    async def fake_get_agent_by_id(agent_id: str):
        if agent_id == "primary-agent":
            return primary_agent
        if agent_id == "target-first":
            return target_first
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")

    monkeypatch.setattr(management_endpoints, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management_endpoints, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(
        management_endpoints,
        "get_agent_registry",
        lambda: SimpleNamespace(invalidate_cache=AsyncMock()),
    )

    async def fake_require_persisted_agent_id(_agent_id: str) -> None:
        return None

    monkeypatch.setattr(management_endpoints, "_require_persisted_agent_id", fake_require_persisted_agent_id)
    create_tool_mock = AsyncMock(
        return_value=ToolData(
            id="tool_123",
            name="hello_tool",
            description="hello tool",
            function_code="def hello_tool() -> dict:\n    return {'ok': True}\n",
            configuration={"source_type": "phone_call", "show_in_timeline": False, "show_in_panel": True},
        )
    )
    monkeypatch.setattr(ToolService, "create_tool", create_tool_mock)
    monkeypatch.setattr(tool_module, "Tool", _FakeTool)
    monkeypatch.setattr(
        management_endpoints,
        "tool_registry",
        SimpleNamespace(invalidate_tenant_state=lambda: None),
    )

    request = ToolRegistrationRequest(
        name="hello_tool",
        description="hello tool",
        function_code="def hello_tool() -> dict:\n    return {'ok': True}\n",
        source_type="phone_call",
        show_in_timeline=False,
        show_in_panel=True,
        target_agent_ids=["target-first", "missing-target"],
    )

    with pytest.raises(HTTPException) as exc_info:
        await management_endpoints.register_tool(
            request=request,
            id="primary-agent",
            current_user=SimpleNamespace(
                auth0_user_id="dev|local-dev-user",
                principal_type="user",
                token_scopes=["tools:write"],
                raw_token=None,
            ),
        )

    assert exc_info.value.status_code == 404
    assert create_tool_mock.await_count == 0
    assert db.assign_calls == []


@pytest.mark.asyncio
async def test_register_tool_registers_all_valid_targets(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    from framework.services.tool_service import ToolData, ToolService
    import framework.tools.tool as tool_module

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)

    management_endpoints = importlib.import_module("app.endpoints.management")
    shared_endpoints = importlib.import_module("app.endpoints.shared")
    ToolRegistrationRequest = shared_endpoints.ToolRegistrationRequest

    class _FakeTool:
        def __init__(self, name: str, **kwargs: object):
            self.name = name
            self._id = "runtime_tool_id"
            self.kwargs = kwargs
            self.auth = None
            self.supports_async = False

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
            return True

    class _FakeRegistry:
        def __init__(self):
            self.invalidations: list[str | None] = []

        async def invalidate_cache(self, agent_id: str | None = None) -> None:
            self.invalidations.append(agent_id)

    primary_agent = _FakeAgent("primary")
    target_first = _FakeAgent("target-first")
    target_last = _FakeAgent("target-last")
    db = _FakeDB()
    registry = _FakeRegistry()
    agents = {
        "primary-agent": primary_agent,
        "target-first": target_first,
        "target-last": target_last,
    }
    invalidations: list[bool] = []

    async def fake_get_agent_by_id(agent_id: str):
        agent = agents.get(agent_id)
        if agent is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
        return agent

    monkeypatch.setattr(management_endpoints, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management_endpoints, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management_endpoints, "get_agent_registry", lambda: registry)

    async def fake_require_persisted_agent_id(_agent_id: str) -> None:
        return None

    monkeypatch.setattr(management_endpoints, "_require_persisted_agent_id", fake_require_persisted_agent_id)
    create_tool_mock = AsyncMock(
        return_value=ToolData(
            id="tool_123",
            name="hello_tool",
            description="hello tool",
            function_code="def hello_tool() -> dict:\n    return {'ok': True}\n",
            configuration={
                "source_type": "phone_call",
                "show_in_timeline": False,
                "show_in_panel": True,
                "integration_dependencies": [
                    {
                        "provider_id": "perplexity",
                        "required": True,
                        "visibility": "catalog",
                        "capability": "web_search",
                    }
                ],
            },
        )
    )
    monkeypatch.setattr(ToolService, "create_tool", create_tool_mock)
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
        source_type="phone_call",
        show_in_timeline=False,
        show_in_panel=True,
        integration_dependencies=[{"provider_id": "perplexity", "capability": "web_search"}],
        target_agent_ids=["target-first", "target-last"],
    )

    result = await management_endpoints.register_tool(
        request=request,
        id="primary-agent",
        current_user=SimpleNamespace(
            auth0_user_id="dev|local-dev-user",
            principal_type="user",
            token_scopes=["tools:write"],
            raw_token=None,
        ),
    )

    assert result["persisted"] is True
    assert db.assign_calls == [
        ("primary-agent", "hello_tool"),
        ("target-first", "hello_tool"),
        ("target-last", "hello_tool"),
    ]
    assert primary_agent.registered_tools == ["hello_tool"]
    assert target_first.registered_tools == ["hello_tool"]
    assert target_last.registered_tools == ["hello_tool"]
    assert invalidations == [True]
    assert registry.invalidations == [None]
    assert create_tool_mock.await_count == 1


@pytest.mark.asyncio
async def test_register_tool_rejects_missing_sub_agent_before_create(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    from fastapi import HTTPException

    from framework.services.tool_service import ToolService
    import framework.tools.tool as tool_module

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)

    management_endpoints = importlib.import_module("app.endpoints.management")
    shared_endpoints = importlib.import_module("app.endpoints.shared")
    ToolRegistrationRequest = shared_endpoints.ToolRegistrationRequest

    class _FakeAgent:
        name = "primary"

    class _FakeDB:
        assign_calls: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assign_calls.append((agent_id, tool_name))
            return True

    db = _FakeDB()
    create_tool_mock = AsyncMock()

    async def fake_require_sub_agent(_agent, subagent_id: str):
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    monkeypatch.setattr(management_endpoints, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management_endpoints, "get_agent_by_id", AsyncMock(return_value=_FakeAgent()))
    monkeypatch.setattr(management_endpoints, "require_sub_agent", fake_require_sub_agent)
    monkeypatch.setattr(management_endpoints, "_require_persisted_agent_id", AsyncMock())
    monkeypatch.setattr(ToolService, "create_tool", create_tool_mock)
    monkeypatch.setattr(
        tool_module,
        "Tool",
        lambda name, **_kwargs: SimpleNamespace(
            id="runtime_tool_id",
            name=name,
            auth=None,
            supports_async=False,
        ),
    )
    monkeypatch.setattr(
        management_endpoints,
        "tool_registry",
        SimpleNamespace(invalidate_tenant_state=lambda: None),
    )

    request = ToolRegistrationRequest(
        name="hello_tool",
        description="hello tool",
        function_code="def hello_tool() -> dict:\n    return {'ok': True}\n",
        target_sub_agent_id="missing-sub-agent",
    )

    with pytest.raises(HTTPException) as exc_info:
        await management_endpoints.register_tool(
            request=request,
            id="primary-agent",
            current_user=SimpleNamespace(
                auth0_user_id="dev|local-dev-user",
                principal_type="user",
                token_scopes=["tools:write"],
                raw_token=None,
            ),
        )

    assert exc_info.value.status_code == 404
    assert create_tool_mock.await_count == 0
    assert db.assign_calls == []


@pytest.mark.asyncio
async def test_register_tool_threads_evictable_to_runtime_tool(monkeypatch: pytest.MonkeyPatch):
    """POST /tools with evictable=true reaches ToolService.create_tool and the runtime Tool."""
    import importlib
    from pathlib import Path
    import sys
    import types

    from framework.services.tool_service import ToolData, ToolService
    import framework.tools.tool as tool_module

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)

    management_endpoints = importlib.import_module("app.endpoints.management")
    shared_endpoints = importlib.import_module("app.endpoints.shared")
    ToolRegistrationRequest = shared_endpoints.ToolRegistrationRequest

    created_tool_kwargs: list[dict[str, object]] = []

    class _FakeTool:
        def __init__(self, name: str, **kwargs: object):
            self.name = name
            self._id = "runtime_tool_id"
            self.kwargs = kwargs
            self.evictable = bool(kwargs.get("evictable", False))
            self.auth = None
            self.supports_async = False
            created_tool_kwargs.append(kwargs)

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
            self.registered_tools: list[_FakeTool] = []

        def register_tool(self, tool: _FakeTool) -> None:
            self.tool_manager._tools_by_id[tool.id] = tool
            self.tool_manager._tools_by_name[tool.name] = tool
            self.registered_tools.append(tool)

    class _FakeDB:
        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            return True

    primary_agent = _FakeAgent("primary")
    db = _FakeDB()
    invalidations: list[bool] = []

    class _FakeRegistry:
        def __init__(self) -> None:
            self.invalidations: list[str | None] = []

        async def invalidate_cache(self, agent_id: str | None = None) -> None:
            self.invalidations.append(agent_id)

    registry = _FakeRegistry()

    monkeypatch.setattr(management_endpoints, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management_endpoints, "get_agent_by_id", AsyncMock(return_value=primary_agent))
    monkeypatch.setattr(management_endpoints, "get_agent_registry", lambda: registry)

    async def fake_require_persisted_agent_id(_agent_id: str) -> None:
        return None

    monkeypatch.setattr(management_endpoints, "_require_persisted_agent_id", fake_require_persisted_agent_id)
    create_tool_mock = AsyncMock(
        return_value=ToolData(
            id="tool_evictable",
            name="evictable_tool",
            description="hello tool",
            function_code="def evictable_tool() -> dict:\n    return {'ok': True}\n",
            configuration={"evictable": True, "secure_execution": True},
        )
    )
    monkeypatch.setattr(ToolService, "create_tool", create_tool_mock)
    monkeypatch.setattr(tool_module, "Tool", _FakeTool)
    monkeypatch.setattr(
        management_endpoints,
        "tool_registry",
        SimpleNamespace(invalidate_tenant_state=lambda: invalidations.append(True)),
    )

    request = ToolRegistrationRequest(
        name="evictable_tool",
        description="hello tool",
        function_code="def evictable_tool() -> dict:\n    return {'ok': True}\n",
        evictable=True,
    )

    result = await management_endpoints.register_tool(
        request=request,
        id="primary-agent",
        current_user=SimpleNamespace(
            auth0_user_id="dev|local-dev-user",
            principal_type="user",
            token_scopes=["tools:write"],
            raw_token=None,
        ),
    )

    assert result["persisted"] is True
    assert create_tool_mock.await_args.kwargs["evictable"] is True
    assert created_tool_kwargs[0]["evictable"] is True
    assert primary_agent.registered_tools[0].evictable is True
    assert registry.invalidations == [None]


def test_extract_text_from_content_extracts_text_parts():
    from framework.vision.content_parts import extract_text_from_content

    user_input = [
        {"type": "text", "text": "Please summarize this image"},
        {"type": "image_url", "image_url": {"url": "https://example.com/cat.png", "detail": "auto"}},
        {"type": "text", "text": "Focus on errors in the graph."},
    ]

    normalized = extract_text_from_content(user_input)

    assert normalized == "Please summarize this image\n\nFocus on errors in the graph."


@pytest.mark.asyncio
async def test_agent_config_rejects_invalid_knowledge_base_ids_before_scalar_update(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)
    management = importlib.import_module("app.endpoints.management")
    shared = importlib.import_module("app.endpoints.shared")

    db = SimpleNamespace(update_agent=AsyncMock(), get_knowledge_bases=AsyncMock(return_value=[]))
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))

    async def _reject(_db, _kb_ids):  # noqa: ANN001
        raise ValueError("bad kb")

    monkeypatch.setattr(management, "validate_knowledge_base_ids", _reject)

    with pytest.raises(management.HTTPException) as exc:
        await management._apply_agent_config_updates(
            "agent-1",
            shared.AgentConfigUpdate(system_prompt="new prompt", knowledge_bases=["not-a-kb"]),
        )

    assert exc.value.status_code == 422
    db.update_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_config_update_persists_icon_color_in_metadata(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)
    management = importlib.import_module("app.endpoints.management")
    shared = importlib.import_module("app.endpoints.shared")

    db = SimpleNamespace(
        get_agent=AsyncMock(return_value=SimpleNamespace(metadata={"existing": "value"})),
        update_agent=AsyncMock(return_value=SimpleNamespace(id="agent-1")),
        get_knowledge_bases=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        management,
        "get_agent_registry",
        lambda: SimpleNamespace(invalidate_cache=AsyncMock()),
    )

    runtime_agent = SimpleNamespace(
        name="MainAgent",
        description="Updated description",
        icon="cpu_chip",
        icon_color="green",
        system_prompt="Prompt",
        config=SimpleNamespace(
            llm_config={"model": "gpt-5.4", "temperature": 0.1},
            custom_instructions=None,
            additional_context=None,
            max_turns=10,
            voice="default",
            style="default",
            verbosity="medium",
            enable_planning=False,
            enable_reflection=False,
            max_reflection_attempts=3,
        ),
        list_tools=lambda: [],
        list_sub_agents=lambda: [],
    )
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(return_value=runtime_agent))

    response = await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(
            description="Updated description",
            icon="cpu_chip",
            icon_color="green",
        ),
    )

    update_payload = db.update_agent.await_args.args[1]
    assert update_payload["description"] == "Updated description"
    assert update_payload["icon"] == "cpu_chip"
    assert update_payload["metadata"] == {"existing": "value", "icon_color": "green"}
    assert "icon_color" not in update_payload
    assert response.icon_color == "green"


@pytest.mark.asyncio
async def test_retrieval_tool_uses_exact_search_params(monkeypatch: pytest.MonkeyPatch):
    import tools.internal.retrieval as retrieval_module

    captured_params = []

    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    async def _fake_search_multiple_kbs(*, params, **_kwargs):  # noqa: ANN001
        captured_params.append(params)
        return {"results": [], "total_results": 0, "search_metadata": {}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    results = [
        result
        async for result in retrieval_module.retrieval(
            query="docs",
            limit=7,
            search_type="keyword",
        )
    ]

    assert results
    assert captured_params[0].query == "docs"
    assert captured_params[0].top_k == 7
    assert captured_params[0].search_type.value == "keyword"
    assert captured_params[0].metadata_filters is None
    assert captured_params[0].freshness_boost is None


@pytest.mark.asyncio
async def test_direct_retrieval_capability_binds_agent_kb_scope(monkeypatch: pytest.MonkeyPatch):
    import app.endpoints.capabilities as capabilities
    from framework.context.tool_context import clear_context, get_agent_id, get_knowledge_bases

    clear_context()
    seen_context: dict[str, object] = {}

    class _FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-1"
        config = SimpleNamespace(id="agent-config-1")

        def retrieve(self, **_kwargs):  # noqa: ANN001
            async def _events():
                seen_context["agent_id"] = get_agent_id()
                seen_context["knowledge_bases"] = get_knowledge_bases()
                yield Event.end(call_id="retrieve_agent-db-1", result={"total_results": 0})

            return _events()

    monkeypatch.setattr(capabilities, "get_agent_by_id", AsyncMock(return_value=_FakeAgent()))
    monkeypatch.setattr(capabilities, "_load_capability_history", AsyncMock(return_value=[]))

    monkeypatch.setattr(
        capabilities,
        "resolve_requested_agent_knowledge_base_scope",
        AsyncMock(return_value=["550e8400-e29b-41d4-a716-446655440000"]),
    )
    resolve_scope = capabilities.resolve_requested_agent_knowledge_base_scope
    current_user = SimpleNamespace(
        auth0_user_id="auth0|user",
        tenant_name="tenant-a",
        principal_type="user",
        token_scopes=[],
        raw_token=None,
    )

    try:
        response = await capabilities.call_retrieval_capability(
            capabilities.CapabilityRequest(
                query="refund policy",
                knowledge_bases=["550e8400-e29b-41d4-a716-446655440000"],
            ),
            id="agent-db-1",
            current_user=current_user,
            credentials=SimpleNamespace(credentials="token"),
        )
    finally:
        clear_context()

    assert response == {"result": {"total_results": 0}}
    resolve_scope.assert_awaited_once_with(
        agent_db_id="agent-db-1",
        agent_name="MainAgent",
        requested_kb_ids=["550e8400-e29b-41d4-a716-446655440000"],
        current_user=current_user,
    )
    assert seen_context == {
        "agent_id": "agent-db-1",
        "knowledge_bases": ["550e8400-e29b-41d4-a716-446655440000"],
    }


@pytest.mark.asyncio
async def test_direct_retrieval_capability_binds_empty_kb_scope(monkeypatch: pytest.MonkeyPatch):
    import app.endpoints.capabilities as capabilities
    from framework.context.tool_context import clear_context, get_knowledge_bases

    clear_context()
    seen_context: dict[str, object] = {}

    class _FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-1"
        config = SimpleNamespace(id="agent-config-1")

        def retrieve(self, **kwargs):  # noqa: ANN001
            async def _events():
                seen_context["knowledge_bases"] = get_knowledge_bases()
                seen_context["retrieve_arg"] = kwargs.get("knowledge_bases")
                yield Event.end(call_id="retrieve_agent-db-1", result={"total_results": 0})

            return _events()

    monkeypatch.setattr(capabilities, "get_agent_by_id", AsyncMock(return_value=_FakeAgent()))
    monkeypatch.setattr(capabilities, "_load_capability_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.get_database",
        AsyncMock(side_effect=AssertionError("empty scope needs no DB")),
    )

    try:
        response = await capabilities.call_retrieval_capability(
            capabilities.CapabilityRequest(query="refund policy", knowledge_bases=[]),
            id="agent-db-1",
            current_user=SimpleNamespace(
                auth0_user_id="auth0|user",
                tenant_name="tenant-a",
                principal_type="user",
                token_scopes=[],
                raw_token=None,
            ),
            credentials=SimpleNamespace(credentials="token"),
        )
    finally:
        clear_context()

    assert response == {"result": {"total_results": 0}}
    assert seen_context == {"knowledge_bases": [], "retrieve_arg": []}


@pytest.mark.asyncio
async def test_agent_does_not_run_retrieval_before_llm():
    from framework.agents.agent import Agent
    from framework.models.executable import ExecutionContext

    class _StopBeforeLlm(Exception):
        pass

    retrieve_called = False

    async def _stop_before_llm(**_kwargs):  # noqa: ANN003
        raise _StopBeforeLlm

    async def _fail_if_retrieved(**_kwargs):  # noqa: ANN003
        nonlocal retrieve_called
        retrieve_called = True
        yield Event.end(call_id="retrieve_agent-db-1", result={"total_results": 0})

    agent = Agent.__new__(Agent)
    agent.name = "TestAgent"
    agent.config = SimpleNamespace(id="agent-db-1")
    agent._llm_service = object()
    agent._ensure_initialized = lambda: None  # type: ignore[method-assign]
    agent.retrieve = _fail_if_retrieved  # type: ignore[method-assign]
    agent._prepare_run = _stop_before_llm  # type: ignore[method-assign]

    with pytest.raises(_StopBeforeLlm):
        async for _ in agent._do(
            input="Need context",
            context=ExecutionContext(call_id="agent-call", conversation_history=[]),
        ):
            pass

    assert retrieve_called is False
