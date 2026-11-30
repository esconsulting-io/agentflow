import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from framework.models.enums import ExecutionType
from framework.models.executable import USER_INTERACTION_EVENT_TYPES, Event, EventType, Executable
from framework.prompts.agent_blocks import get_agent_blocks
from framework.registry import TenantToolState
from framework.services import question_manager as question_manager_module
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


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
    reset_process_settings(monkeypatch, "UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS")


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
    configure_process_settings(monkeypatch, UVICORN_WORKERS="2")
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
    probe = _UserContextProbeExecutable(name="display-metadata-probe", label="Display metadata probe")

    first = probe.get_display_metadata()
    second = probe.get_display_metadata()

    assert first is not second

    first["show_in_timeline"] = False
    first["display_name"] = "mutated"

    third = probe.get_display_metadata()
    assert third["show_in_timeline"] is True
    assert third["display_name"] == "Display metadata probe"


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
