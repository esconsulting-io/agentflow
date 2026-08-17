import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from config.settings import DEFAULT_REFLECTION_LLM_MODEL
from framework.models.enums import ExecutionType
from framework.models.executable import USER_INTERACTION_EVENT_TYPES, Event, EventType, Executable
from framework.models.memory_policy import MemoryPolicy
from framework.prompts.agent_blocks import get_agent_blocks
from framework.registry import TenantToolState
from framework.services import question_manager as question_manager_module
from framework.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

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
    assert "available_skills" not in get_agent_blocks("RecordsAgent", role=ExecutionType.SUB_AGENT)
    assert "available_skills" not in get_agent_blocks("MeetingsAgent", role=ExecutionType.SUB_AGENT)
    assert "available_skills" not in get_agent_blocks("EmailsAgent", role=ExecutionType.SUB_AGENT)


@pytest.mark.asyncio
async def test_executable_run_propagates_user_id_into_context():
    probe = _UserContextProbeExecutable(name="user-context-probe")
    events = []
    async for event in probe.run(
        "hello", stream=True, verbose=False, user_id=canonical_test_user_id("auth0|probe-user")
    ):
        events.append(event)

    delta_events = [event for event in events if event.type == EventType.DELTA]
    assert delta_events
    assert delta_events[0].content == canonical_test_user_id("auth0|probe-user")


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
        )
        == []
    )

    state._tenant_active_assignments[user_tool.name].add("MainAgent")
    assert state._resolve_effective_tools_for_agent(
        "MainAgent",
        code_tools={},
    ) == [user_tool]


def test_tenant_tool_state_explicit_inactive_assignment_hides_code_tool():
    state = TenantToolState()
    code_tool = Tool(name="code_tool", description="code", func=lambda: "ok")

    assert (
        state._resolve_effective_tools_for_agent(
            "MainAgent",
            code_tools={code_tool.name: code_tool},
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
            self.role = ExecutionType.TOOL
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

        def replace_tool(self, tool: _FakeTool) -> None:
            self._tools_by_id[tool.id] = tool
            self._tools_by_name[tool.name] = tool
            primary_agent.registered_tools.append(tool)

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
        def __init__(self) -> None:
            self.assignments: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assignments.append((agent_id, tool_name))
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

    async def fake_resolve_persisted_agent_db_id(_agent_ref: str) -> str:
        return "primary-agent-db-id"

    monkeypatch.setattr(management_endpoints, "_resolve_persisted_agent_db_id", fake_resolve_persisted_agent_db_id)
    create_tool_mock = AsyncMock(
        return_value=ToolData(
            id="tool_evictable",
            name="evictable_tool",
            description="hello tool",
            function_code="export function evictable_tool() { return { ok: true }; }",
            configuration={"evictable": True, "secure_execution": True},
        )
    )
    monkeypatch.setattr(ToolService, "create_tool", create_tool_mock)
    monkeypatch.setattr(
        management_endpoints,
        "_resolve_tool_registration_runtime",
        lambda _request: {"sandbox_mode": "deno", "export_name": "evictable_tool", "param_names": []},
    )
    monkeypatch.setattr(tool_module, "Tool", _FakeTool)
    monkeypatch.setattr(
        management_endpoints,
        "tool_registry",
        SimpleNamespace(invalidate_tenant_state=lambda: invalidations.append(True)),
    )

    request = ToolRegistrationRequest(
        name="evictable_tool",
        description="hello tool",
        function_code="export function evictable_tool() { return { ok: true }; }",
        export_name="evictable_tool",
        evictable=True,
    )

    result = await management_endpoints.register_tool(
        request=request,
        id="primary-agent",
        current_user=authenticated_principal_fixture(
            user_id=canonical_test_user_id("dev|local-dev-user"),
            tenant_name="tenant-a",
            principal_type="user",
            token_scopes=["tools:write"],
        ),
    )

    assert result["persisted"] is True
    assert create_tool_mock.await_args.kwargs["evictable"] is True
    assert created_tool_kwargs[0]["evictable"] is True
    assert primary_agent.registered_tools[0].evictable is True
    assert db.assignments == [("primary-agent-db-id", "tool_evictable")]
    assert registry.invalidations == [None]


@pytest.mark.asyncio
async def test_register_tool_rolls_back_when_assignment_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.endpoints import management
    from app.endpoints.shared import ToolRegistrationRequest
    from framework.services.tool_service import ToolData, ToolService

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_resolve_agent_db_id(_agent_ref: str) -> str:
        return "agent-db-id"

    class FakeDB:
        async def assign_tool_to_agent(self, _agent_id: str, _tool_id: str) -> bool:
            raise RuntimeError("assignment failed")

        async def unassign_tool_from_agent(self, _agent_id: str, _tool_id: str) -> bool:
            return True

    persisted = ToolData(
        id="tool-id",
        name="rollback_tool",
        description="Rollback this tool.",
        function_code="export function rollback_tool() { return { ok: true }; }",
    )
    primary_agent = SimpleNamespace(tool_manager=SimpleNamespace())
    delete_tool_mock = AsyncMock()

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "_resolve_persisted_agent_db_id", fake_resolve_agent_db_id)
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(return_value=primary_agent))
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=FakeDB()))
    monkeypatch.setattr(ToolService, "create_tool", AsyncMock(return_value=persisted))
    monkeypatch.setattr(ToolService, "delete_tool", delete_tool_mock)
    monkeypatch.setattr(
        management,
        "_resolve_tool_registration_runtime",
        lambda _request: {"sandbox_mode": "deno", "export_name": "rollback_tool", "param_names": []},
    )

    with pytest.raises(RuntimeError, match="assignment failed"):
        await management.register_tool(
            ToolRegistrationRequest(
                name="rollback_tool",
                description="Rollback this tool.",
                function_code=persisted.function_code or "",
                export_name="rollback_tool",
            ),
            id="agent-id",
            current_user=authenticated_principal_fixture(
                user_id=canonical_test_user_id("dev|rollback-user"),
                tenant_name="tenant-a",
                principal_type="user",
                token_scopes=["tools:write"],
            ),
        )

    delete_tool_mock.assert_awaited_once_with("tool-id")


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

    db = SimpleNamespace(
        get_agent=AsyncMock(return_value=SimpleNamespace(metadata={}, is_system_agent=False, name="agent-1")),
        update_agent_configuration_in_session=AsyncMock(),
    )
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))

    async def _reject(_db, _kb_ids, *, agent_id):  # noqa: ANN001
        assert agent_id == "agent-1"
        raise ValueError("bad kb")

    monkeypatch.setattr(management, "validate_knowledge_base_ids", _reject)

    with pytest.raises(management.HTTPException) as exc:
        await management._apply_agent_config_updates(
            "agent-1",
            shared.AgentConfigUpdate(description="new description", kb_ids=[str(uuid.uuid4())]),
        )

    assert exc.value.status_code == 422
    db.update_agent_configuration_in_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_config_update_preserves_omitted_and_clears_null_mention_types(monkeypatch: pytest.MonkeyPatch):
    import importlib
    from pathlib import Path
    import sys
    import types

    endpoints_package = types.ModuleType("app.endpoints")
    endpoints_package.__path__ = [str(Path(__file__).resolve().parents[3] / "app" / "endpoints")]
    monkeypatch.setitem(sys.modules, "app.endpoints", endpoints_package)
    management = importlib.import_module("app.endpoints.management")
    shared = importlib.import_module("app.endpoints.shared")

    tool_id, kb_id, skill_id, artifact_id = (str(uuid.uuid4()) for _ in range(4))

    class _FakeSession:
        async def commit(self):
            return None

    class _FakeSessionFactory:
        async def __aenter__(self):
            return _FakeSession()

        async def __aexit__(self, *_exc):
            return False

    db = SimpleNamespace(
        get_agent=AsyncMock(
            return_value=SimpleNamespace(
                metadata={"existing": "value", "mention_type_keys": ["contact"]},
                is_system_agent=True,
                name="MainAgent",
            )
        ),
        update_agent_configuration_in_session=AsyncMock(return_value=SimpleNamespace(id="agent-1")),
        async_session_factory=lambda: _FakeSessionFactory(),
        get_knowledge_bases=AsyncMock(return_value=[kb_id]),
        get_skills=AsyncMock(return_value=[skill_id]),
        get_artifacts=AsyncMock(return_value=[artifact_id]),
        get_guardrails=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management, "validate_tool_ids", AsyncMock(return_value=[tool_id]))
    monkeypatch.setattr(management, "validate_knowledge_base_ids", AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(management, "validate_skill_ids", AsyncMock(return_value=[skill_id]))
    monkeypatch.setattr(management, "validate_artifact_ids", AsyncMock(return_value=[artifact_id]))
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
            memory_policy=MemoryPolicy(),
            custom_instructions=None,
            additional_context=None,
            max_turns=10,
            voice="default",
            style="default",
            verbosity="medium",
            prompt_chips=None,
            enable_reflection=False,
            max_reflection_attempts=3,
            reflection_model=DEFAULT_REFLECTION_LLM_MODEL,
            reflection_criteria=None,
        ),
        list_tools=lambda: [],
        list_sub_agents=lambda: [],
    )
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(return_value=runtime_agent))
    monkeypatch.setattr(
        management,
        "resolve_agent_tool_snapshot",
        AsyncMock(
            side_effect=lambda _session, _agent_id, *, requested_tool_ids, **_kwargs: (
                list(requested_tool_ids) if requested_tool_ids is not None else [],
                requested_tool_ids is None,
            )
        ),
    )
    monkeypatch.setattr(
        management,
        "get_active_agent_tool_assignments",
        AsyncMock(
            return_value={
                "agent-1": management.ActiveAgentToolAssignments(
                    agent_id="agent-1",
                    agent_name="MainAgent",
                    tool_fingerprints=(),
                )
            }
        ),
    )

    await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(description="Updated description", icon_color="green"),
    )

    preserved_payload = db.update_agent_configuration_in_session.await_args.args[2]
    assert preserved_payload["metadata"] == {
        "existing": "value",
        "mention_type_keys": ["contact"],
        "icon_color": "green",
    }

    db.update_agent_configuration_in_session.reset_mock()
    response = await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(
            description="Updated description",
            icon="cpu_chip",
            icon_color="green",
            prompt_chips=None,
            mention_type_keys=None,
            tool_ids=[tool_id],
            kb_ids=[kb_id],
            skill_ids=[skill_id],
            artifact_ids=[artifact_id],
        ),
    )

    update_payload = db.update_agent_configuration_in_session.await_args.args[2]
    assert update_payload["description"] == "Updated description"
    assert update_payload["icon"] == "cpu_chip"
    assert update_payload["metadata"] == {"existing": "value", "icon_color": "green"}
    assert update_payload["prompt_chips"] is None
    assert "icon_color" not in update_payload
    assert db.update_agent_configuration_in_session.await_args.kwargs == {
        "tool_ids": [tool_id],
        "kb_ids": [kb_id],
        "skill_ids": [skill_id],
        "artifact_ids": [artifact_id],
        "guardrail_ids": None,
        "tool_approval_overrides": None,
        "preserve_existing_tool_sources": False,
    }
    assert response.icon_color == "green"
    assert response.prompt_chips_source == "default"

    # Explicit null on reflection_criteria clears the rubric addendum: it must
    # survive the exclude_none dump and reach the write path as None.
    db.update_agent_configuration_in_session.reset_mock()
    await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(reflection_criteria=None),
    )
    cleared_payload = db.update_agent_configuration_in_session.await_args.args[2]
    assert cleared_payload["reflection_criteria"] is None

    # Empty string clears it too, normalized to a stored NULL for consistency.
    db.update_agent_configuration_in_session.reset_mock()
    await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(reflection_criteria=""),
    )
    emptied_payload = db.update_agent_configuration_in_session.await_args.args[2]
    assert emptied_payload["reflection_criteria"] is None

    # A concrete rubric passes through untouched.
    db.update_agent_configuration_in_session.reset_mock()
    await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(reflection_criteria="Always cite the source table."),
    )
    set_payload = db.update_agent_configuration_in_session.await_args.args[2]
    assert set_payload["reflection_criteria"] == "Always cite the source table."

    # Omission leaves the column unchanged (absent from the payload).
    db.update_agent_configuration_in_session.reset_mock()
    await management._apply_agent_config_updates(
        "agent-1",
        shared.AgentConfigUpdate(description="Updated description"),
    )
    omitted_payload = db.update_agent_configuration_in_session.await_args.args[2]
    assert "reflection_criteria" not in omitted_payload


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
