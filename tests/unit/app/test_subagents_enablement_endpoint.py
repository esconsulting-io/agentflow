from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from fastapi import HTTPException, status
import pytest

from app.endpoints import subagents
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType

pytestmark = pytest.mark.unit


class _FakeDB:
    async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
        return []


def _agent(metadata: dict | None = None) -> AgentConfig:
    return AgentConfig(id="child", name="Child", description="Child agent", metadata=metadata or {})


def _agent_with_timestamps(metadata: dict | None = None, *, label: str | None = None) -> AgentConfig:
    now = datetime(2026, 1, 1, 12, 0, 0)
    return AgentConfig(
        id="child",
        name="Child",
        label=label,
        description="Child agent",
        metadata=metadata or {},
        created_at=now,
        updated_at=now,
    )


class _FakeRegistry:
    async def invalidate_cache(self, _agent_id: str) -> None:
        return None


@pytest.mark.asyncio
async def test_create_sub_agent_invalidates_parent_and_created_child_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalidated_agent_ids: list[str] = []

    class RecordingRegistry:
        async def invalidate_cache(self, agent_id: str) -> None:
            invalidated_agent_ids.append(agent_id)

    async def fake_require_admin(_current_user):
        return None

    async def fake_create_sub_agent(**_kwargs):
        return _agent_with_timestamps({"require_approval": False})

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", fake_create_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: RecordingRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.create_sub_agent(
        subagents.SubAgentCreateRequest(name="Child", description="Child agent"),
        id="parent",
        current_user=SimpleNamespace(auth0_user_id="user"),
    )

    assert result.id == "child"
    assert invalidated_agent_ids == ["parent", "child"]


@pytest.mark.asyncio
async def test_create_sub_agent_forwards_empty_resource_selections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict[str, object] = {}

    async def fake_require_admin(_current_user):
        return None

    async def fake_create_sub_agent(**kwargs):
        captured_kwargs.update(kwargs)
        return _agent_with_timestamps({"require_approval": False, "label": "Research Helper"}, label="Research Helper")

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", fake_create_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.create_sub_agent(
        subagents.SubAgentCreateRequest(
            name="Child",
            label="Research Helper",
            description="Child agent",
            tool_assignments=[],
            knowledge_bases=[],
            skill_ids=[],
            artifact_ids=[],
        ),
        id="parent",
        current_user=SimpleNamespace(auth0_user_id="user"),
    )

    assert result.label == "Research Helper"
    assert captured_kwargs["label"] == "Research Helper"
    assert captured_kwargs["tool_assignments"] == []
    assert captured_kwargs["knowledge_bases"] == []
    assert captured_kwargs["skill_ids"] == []
    assert captured_kwargs["artifact_ids"] == []


@pytest.mark.asyncio
async def test_get_sub_agent_config_denies_disabled_relationship_to_non_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        if include_disabled:
            return _agent()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.get_sub_agent_config(
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(principal_type="user"),
        )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_get_sub_agent_config_preserves_404_for_missing_relationship(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    include_disabled_values: list[bool] = []

    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        include_disabled_values.append(include_disabled)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        raise AssertionError("admin fallback should not run for missing relationships")

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.get_sub_agent_config(
            id="parent",
            subagent_id="missing-child",
            current_user=SimpleNamespace(principal_type="user"),
        )

    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
    assert include_disabled_values == [False, True]


@pytest.mark.asyncio
async def test_get_sub_agent_config_allows_admin_to_read_disabled_relationship(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    include_disabled_values: list[bool] = []

    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        include_disabled_values.append(include_disabled)
        if include_disabled:
            return _agent()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return _FakeDB()

    async def fake_list_sub_agents(_parent_id: str):
        return []

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agents", fake_list_sub_agents)

    result = await subagents.get_sub_agent_config(
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(principal_type="user"),
    )

    assert include_disabled_values == [False, True]
    assert result["name"] == "Child"


@pytest.mark.asyncio
async def test_get_sub_agent_config_exposes_dispatch_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        return _agent({"require_approval": True})

    async def fake_get_database():
        return _FakeDB()

    async def fake_list_sub_agents(_parent_id: str):
        return []

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agents", fake_list_sub_agents)

    result = await subagents.get_sub_agent_config(
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(principal_type="user"),
    )

    assert result["require_approval"] is True


@pytest.mark.asyncio
async def test_update_sub_agent_response_uses_relationship_enabled_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict = {}

    async def fake_require_admin(_current_user):
        return None

    async def fake_update_sub_agent(**kwargs):
        captured_kwargs.update(kwargs)
        return _agent_with_timestamps({"require_approval": True})

    async def fake_relationship_enabled(_parent_id: str, _child_id: str):
        return False

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents.SubAgentService, "update_sub_agent", fake_update_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "get_relationship_enabled", fake_relationship_enabled)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.update_sub_agent(
        subagents.SubAgentUpdateRequest(
            label="",
            description="Updated",
            require_approval=True,
            skill_ids=[],
            artifact_ids=[],
        ),
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert result.enabled is False
    assert result.require_approval is True
    assert captured_kwargs["updates"]["label"] == ""
    assert captured_kwargs["updates"]["require_approval"] is True
    assert captured_kwargs["updates"]["skill_ids"] == []
    assert captured_kwargs["updates"]["artifact_ids"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_update_sub_agent_enabled_toggles_relationship(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    set_calls: list[tuple[str, str, bool]] = []

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return SimpleNamespace()

    async def fake_require_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return _agent_with_timestamps()

    async def fake_set_relationship_enabled(parent_id: str, child_id: str, requested_enabled: bool):
        set_calls.append((parent_id, child_id, requested_enabled))
        return True

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(subagents.SubAgentService, "require_sub_agent", fake_require_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "set_relationship_enabled", fake_set_relationship_enabled)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.update_sub_agent_enabled(
        subagents.SubAgentAvailabilityUpdate(enabled=enabled),
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert result.enabled is enabled
    assert set_calls == [("parent", "child", enabled)]


@pytest.mark.asyncio
async def test_update_sub_agent_enabled_returns_404_for_missing_relationship(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return SimpleNamespace()

    async def fake_require_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        return _agent_with_timestamps()

    async def fake_set_relationship_enabled(_parent_id: str, _child_id: str, _requested_enabled: bool):
        return False

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(subagents.SubAgentService, "require_sub_agent", fake_require_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "set_relationship_enabled", fake_set_relationship_enabled)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent_enabled(
            subagents.SubAgentAvailabilityUpdate(enabled=False),
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_update_sub_agent_enabled_returns_409_for_cycle_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return SimpleNamespace()

    async def fake_require_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        return _agent_with_timestamps()

    async def fake_set_relationship_enabled(_parent_id: str, _child_id: str, _requested_enabled: bool):
        raise ValueError("cycle detected")

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(subagents.SubAgentService, "require_sub_agent", fake_require_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "set_relationship_enabled", fake_set_relationship_enabled)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent_enabled(
            subagents.SubAgentAvailabilityUpdate(enabled=True),
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_assign_tool_to_subagent_always_activates_assignment_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_id = "11111111-1111-1111-1111-111111111111"
    runtime_tool = SimpleNamespace(id=tool_id, name="parent_tool", role=ExecutionType.TOOL)
    assigned_rows: list[tuple[str, str]] = []
    metadata_updates: list[dict] = []

    class ParentToolManager:
        @staticmethod
        def get_tool_by_id(_tool_id: str):
            return runtime_tool

    class ChildToolManager:
        @staticmethod
        def has_tool_id(_tool_id: str) -> bool:
            return False

    class ChildAgent:
        tool_manager = ChildToolManager()

        @staticmethod
        def register_tool(_tool):
            return None

    class FakeDB:
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(metadata={"tool_assignments": ["parent_tool"]})

        async def update_agent(self, _agent_id: str, update: dict) -> bool:
            metadata_updates.append(update)
            return True

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            assigned_rows.append((agent_id, tool_name))
            return True

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return FakeDB()

    async def fake_get_parent_and_sub_agent(_parent_id: str, _subagent_id: str):
        return SimpleNamespace(tool_manager=ParentToolManager()), ChildAgent()

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_get_parent_and_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)

    await subagents.assign_tool_to_subagent(
        subagents.ToolAssignmentRequest(tool_identifier=tool_id),
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert assigned_rows == [("child", "parent_tool")]
    assert metadata_updates == []


@pytest.mark.asyncio
async def test_remove_tool_from_subagent_always_deactivates_assignment_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_id = "11111111-1111-1111-1111-111111111111"
    runtime_tool = SimpleNamespace(id=tool_id, name="parent_tool", role=ExecutionType.TOOL)
    unassigned_rows: list[tuple[str, str]] = []
    metadata_updates: list[dict] = []

    class ChildToolManager:
        @staticmethod
        def get_tool_by_id(_tool_id: str):
            return runtime_tool

        @staticmethod
        def remove_tool(_tool_name: str) -> bool:
            return True

    class ChildAgent:
        tool_manager = ChildToolManager()

    class FakeDB:
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(metadata={"tool_assignments": []})

        async def update_agent(self, _agent_id: str, update: dict) -> bool:
            metadata_updates.append(update)
            return True

        async def unassign_tool_from_agent(self, agent_id: str, tool_name: str) -> bool:
            unassigned_rows.append((agent_id, tool_name))
            return True

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return FakeDB()

    async def fake_get_parent_and_sub_agent(_parent_id: str, _subagent_id: str):
        return SimpleNamespace(), ChildAgent()

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_get_parent_and_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)

    await subagents.remove_tool_from_subagent(
        id="parent",
        subagent_id="child",
        tool_identifier=tool_id,
        current_user=SimpleNamespace(),
    )

    assert unassigned_rows == [("child", "parent_tool")]
    assert metadata_updates == []
